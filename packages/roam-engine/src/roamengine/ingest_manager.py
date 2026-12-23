"""Starts, watches and stops one RoamIngest subprocess per library. Progress is aggregate counts only.

Everything the subprocess reports (its events and its stderr) also goes into the activity log (activity_log.py),
which the app shows in its log panel and which is kept per run in `<library>/logs/`.
"""
import collections
import json
import os
import random
import subprocess
import sys
import threading
import time

from .activity_log import ActivityLog

STDERR_LINES = 20
PROGRESS_LOG_S = 10                 # at most one "indexed N of M" line this often
HEARTBEAT_LOG_S = 30                # machine load line this often
STALL_WARN_S = 120                  # warn when no file has been saved for this long while files are left


def _dur(s):
    s = int(round(s))
    return f"{s // 3600}h {s % 3600 // 60:02d}m" if s >= 3600 else f"{s // 60}m {s % 60:02d}s" if s >= 60 else f"{s} s"


def _mb(n):
    return f"{(n or 0) / 1e6:,.0f} MB"


class IngestManager:
    def __init__(self, library, python=None, log=None):
        self.library = library
        self.python = python or sys.executable
        self.proc = None
        self.state = dict(running=False)
        self.early = []                                  # newest files of the current run, before any is indexed
        self.lock = threading.RLock()                    # status() is also called with it held (start)
        self.log = log or ActivityLog()

    def start(self, roots, storage="hdd", extra=None):
        with self.lock:
            if self.proc and self.proc.poll() is None:
                raise RuntimeError("an ingest is already running")
            roots = [os.path.abspath(r) for r in roots]
            for r in roots:
                if not os.path.isdir(r):
                    raise FileNotFoundError(f"not a folder: {r}")
                try:
                    inside = os.path.commonpath([os.path.abspath(self.library), r]) == r
                except ValueError:                       # different drives on Windows: cannot be inside
                    inside = False
                if inside:
                    raise ValueError("the library folder must not be inside a source folder")
            if storage not in ("ssd", "hdd"):
                raise ValueError("storage must be 'ssd' or 'hdd'")
            cfg = dict(roots=roots, out_dir=self.library, storage=storage, **(extra or {}))
            self.early = []
            flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
            # The model download (first run only): its own progress bars would flood the log (\r updates), and the
            # Xet transfer writes the file in a few large jumps at the end, so the app could show no progress for
            # minutes. Plain HTTP writes the file as it arrives (measured: 2.8 MB/s vs 2.6 MB/s for Xet on the same
            # line) and resumes a partial file after a failure. RoamIngest reports the progress itself.
            env = dict(os.environ, HF_HUB_DISABLE_PROGRESS_BARS="1", HF_HUB_DISABLE_SYMLINKS_WARNING="1",
                       HF_HUB_DISABLE_XET="1", PYTHONUNBUFFERED="1")
            self.log.open_run_file(os.path.join(self.library, "logs"))
            self.log.add(f"Indexing started: {', '.join(roots)} (drive setting: "
                         f"{'internal SSD' if storage == 'ssd' else 'hard drive / external'})", src="ingest")
            # stdin=DEVNULL: under the desktop app the engine's stdin is a pipe that a thread keeps reading
            # (--exit-with-parent). A child that inherits it hangs at Python start-up on Windows (a pending
            # synchronous read on a pipe blocks the child's checks of its standard handles), so indexing never began.
            self.proc = subprocess.Popen([self.python, "-m", "roamengine.ingest_worker", json.dumps(cfg)],
                                         stdin=subprocess.DEVNULL,
                                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, bufsize=1,
                                         creationflags=flags, env=env, encoding="utf-8", errors="replace")
            now = time.time()
            self.state = dict(running=True, started=now, roots=len(roots), storage=storage, committed=0,
                              total=None, phase="starting")
            self._t = dict(progress=0.0, beat=0.0, last_commit=now, committed=0, stall_warned=False, dl_pct=-1)
            tail = collections.deque(maxlen=STDERR_LINES)
            t_err = threading.Thread(target=self._drain_stderr, args=(self.proc, tail), daemon=True)
            t_err.start()
            threading.Thread(target=self._pump, args=(self.proc, tail, t_err), daemon=True).start()
            return self.status()

    def early_items(self, n):
        """Up to n of the current run's sampled files as (index, kind), for previews while nothing is indexed yet.
        Indexes only: the app never sends a path, and only these files can be shown this way."""
        with self.lock:
            idx = list(range(len(self.early)))
        random.shuffle(idx)
        return [dict(k=k, media_type=self.early[k]["kind"]) for k in idx[:n]]

    def early_path(self, k):
        with self.lock:
            if not 0 <= k < len(self.early):
                raise KeyError(k)
            return self.early[k]["path"], self.early[k]["kind"]

    def _drain_stderr(self, proc, tail):
        """Keep the last lines of stderr (always drained, so the child can never block on a full pipe): into the
        activity log, and as the error text when the worker dies without reporting one (an import error, a crash)."""
        for line in proc.stderr:
            line = line.rstrip()
            if not line:
                continue
            tail.append(line)
            if line.startswith("[ingest] "):             # RoamIngest's own log lines
                text = line[len("[ingest] "):]
                self.log.add(text, level="error" if text.startswith("[error]") else "info", src="ingest")
            else:                                         # Python warnings, tracebacks, native libraries
                low = line.lower()
                level = "error" if ("error" in low or "traceback" in low or "exception" in low) else "warn"
                self.log.add(line, level=level, src="python")

    def _log_event(self, kind, ev, s):
        """One activity-log line per meaningful event; frequent events (progress, download, heartbeat) throttled."""
        t, now, L = self._t, time.time(), self.log.add
        if kind == "starting":
            L(f"Indexing process started (Python {ev.get('python', '?')})", src="ingest")
        elif kind == "discovered":
            L(f"Found {ev.get('media', 0):,} photos and videos ({ev.get('photos', 0):,} photos, {ev.get('videos', 0):,} "
              f"videos): {ev.get('to_process', 0):,} to index, {ev.get('resumed', 0):,} already indexed"
              + (f", {ev['moved']:,} moved" if ev.get("moved") else "")
              + (f", {ev['missing']:,} missing" if ev.get("missing") else ""), src="ingest")
        elif kind == "model_loading":
            L(f"Loading the search model {ev.get('model')}" + (
                " — first time on this computer, downloading it now (about 600 MB, one time only). "
                "Indexing starts as soon as it is downloaded." if ev.get("download") else ""), src="ingest")
        elif kind == "model_download":
            done, total = ev.get("done") or 0, ev.get("total")
            pct = int(100 * done / total) if total else -1
            step = pct // 10 if total else int(done // 50e6)       # every 10%, or every 50 MB if the size is unknown
            if step != t["dl_pct"]:
                t["dl_pct"] = step
                L(f"Downloading the search model: {_mb(done)}" + (f" of {_mb(total)} ({pct}%)" if total else "")
                  + (f" at {ev['mb_s']:.1f} MB/s" if ev.get("mb_s") else ""), src="ingest")
        elif kind == "model_ready":
            L(f"Search model ready on {str(ev.get('device', '?')).upper()} (took {ev.get('load_s', 0):.0f} s)", src="ingest")
            if ev.get("device") == "cpu":
                L("No NVIDIA GPU in use: the search model runs on the processor, so indexing is slower", level="warn",
                  src="ingest")
        elif kind == "progress":
            c, tot = ev.get("committed") or 0, ev.get("total") or s.get("total") or 0
            if c != t["committed"]:
                t["committed"], t["last_commit"], t["stall_warned"] = c, now, False
            if now - t["progress"] >= PROGRESS_LOG_S or c >= tot:
                t["progress"] = now
                L(f"Indexed {c:,} of {tot:,} files", src="ingest")
        elif kind == "heartbeat":
            if now - t["beat"] >= HEARTBEAT_LOG_S:
                t["beat"] = now
                parts = [f"CPU {ev.get('cpu', 0):.0f}%", f"disk {ev.get('disk_mb_s', 0):.0f} MB/s"]
                if ev.get("gpu") is not None:
                    parts.append(f"GPU {ev['gpu']}%")
                parts.append("queued: " + ", ".join(f"{k[2:]} {ev[k]}" for k in ("q_read", "q_photo", "q_gpu", "q_vcpu", "q_vnv") if k in ev))
                L("Working: " + " · ".join(parts), level="debug", src="ingest")
            left = (s.get("total") or 0) - (s.get("committed") or 0)
            if left > 0 and not t["stall_warned"] and now - t["last_commit"] >= STALL_WARN_S:
                t["stall_warned"] = True
                L(f"No file saved for {int((now - t['last_commit']) // 60)} min (CPU {ev.get('cpu', 0):.0f}%, disk "
                  f"{ev.get('disk_mb_s', 0):.0f} MB/s). Very large videos take a while; if this lasts, download "
                  "this log and share it.", level="warn", src="ingest")
        elif kind == "report":
            errs = sum((ev.get("errors") or {}).values())
            total_s = now - s.get("started", now)
            L(f"Indexing finished: {ev.get('files_processed', 0):,} files indexed, {ev.get('files_resumed_skipped', 0):,} "
              f"unchanged, {errs:,} could not be read; {_dur(ev.get('wall_s') or 0)} indexing, {_dur(total_s)} in all "
              "(including scanning folders and loading the search model)", src="ingest")
            for k, n in (ev.get("errors") or {}).items():
                L(f"  could not read {n:,} × {k}", level="warn", src="ingest")
        elif kind == "failed":
            L(f"Indexing failed: {ev.get('error')}", level="error", src="ingest")

    def _pump(self, proc, tail=(), t_err=None):
        for line in proc.stdout:
            try:
                ev = json.loads(line)
            except ValueError:
                line = line.rstrip()
                if line:
                    self.log.add(line, level="info", src="python")
                continue
            kind = ev.get("event")
            with self.lock:
                s = self.state
                if kind == "discovered":
                    self.early = [e for e in (ev.pop("early", None) or []) if isinstance(e, dict) and e.get("path")]
                    s.update(phase="ingesting", media=ev.get("media"), total=ev.get("to_process"),
                             skipped=ev.get("media", 0) - (ev.get("to_process") or 0), work_started=time.time())
                elif kind == "model_loading":
                    s["model"] = dict(state="downloading" if ev.get("download") else "loading", name=ev.get("model"),
                                      done=0, total=None, mb_s=None)
                elif kind == "model_download":
                    m = s.setdefault("model", dict(state="downloading"))
                    m.update(state="downloading", done=ev.get("done"), total=ev.get("total") or m.get("total"),
                             mb_s=ev.get("mb_s"))
                elif kind == "model_ready":
                    s["model"] = dict(state="ready", name=ev.get("model"), device=ev.get("device"), load_s=ev.get("load_s"))
                    s["work_started"] = time.time()      # the ETA counts from here, not from the download
                elif kind == "progress":
                    s.update(committed=ev.get("committed"), total=ev.get("total", s.get("total")))
                elif kind == "heartbeat":
                    s["load"] = {k: ev[k] for k in ("cpu", "disk_mb_s", "gpu") if k in ev}
                elif kind == "report":
                    s.update(phase="done", report={k: v for k, v in ev.items() if k not in ("event", "t")})
                elif kind == "failed":
                    s.update(phase="failed", error=ev.get("error"))
                    if ev.get("report"):
                        s["report"] = ev["report"]
                try:
                    self._log_event(kind, ev, s)
                except Exception as e:  # noqa: BLE001
                    self.log.add(f"(could not describe the '{kind}' event: {type(e).__name__})", level="debug")
        rc = proc.wait()
        if t_err is not None:
            t_err.join(timeout=2)                        # the last stderr lines, read to EOF
        with self.lock:
            if self.proc is proc:
                self.state.update(running=False, rc=rc, finished=time.time())
                if self.state.get("phase") not in ("done", "failed"):
                    if self.state.get("cancelled"):
                        self.state["phase"] = "stopped"
                        self.log.add("Indexing stopped. Run it again to continue where it left off.", src="ingest")
                    else:
                        last = list(tail)
                        self.state.update(phase="failed",
                                          error=last[-1] if last else f"the indexing process exited with code {rc}")
                        self.log.add(f"The indexing process exited unexpectedly (code {rc}): {self.state['error']}",
                                     level="error", src="ingest")
        self.log.close_run_file()

    def cancel(self):
        with self.lock:
            if self.proc and self.proc.poll() is None:
                self.state["cancelled"] = True
                self.log.add("Stopping indexing (requested)", src="ingest")
                self.proc.terminate()                    # kill-safe: per-file commits, the next run resumes
        return self.status()

    def status(self):
        with self.lock:
            s = {k: (dict(v) if isinstance(v, dict) else v) for k, v in self.state.items()}
        if s.get("running"):
            s["elapsed_s"] = round(time.time() - s["started"], 1)
        if s.get("running") and s.get("total"):
            done = s.get("committed") or 0
            el = time.time() - s.get("work_started", s["started"])
            s["eta_s"] = round(el / done * (s["total"] - done), 0) if done else None
        m = s.get("model")
        if s.get("running") and m and m.get("state") == "downloading" and m.get("total") and m.get("mb_s"):
            m["eta_s"] = round(max(0, m["total"] - (m.get("done") or 0)) / 1e6 / m["mb_s"])
        return s
