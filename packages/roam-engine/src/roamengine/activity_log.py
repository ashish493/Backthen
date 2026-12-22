"""The activity log behind the app's log panel: what the engine and the indexer are doing, line by line.

Lines live in memory (the newest MAX_LINES) and, for each indexing run, in `<library>/logs/ingest-<time>.log`, so
what happened is still there after the app is closed or crashes. The newest run's file is read back on start-up.
Lines say what the program is doing (phases, counts, speeds, warnings and errors). Folder paths appear only where
the user chose them (the folders being indexed); file names are never logged by RoamIngest.
"""
import collections
import glob
import logging
import os
import threading
import time

MAX_LINES = 5000
KEEP_RUN_FILES = 10
LEVELS = ("debug", "info", "warn", "error")


def fmt(rec):
    ts = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(rec["t"]))
    return f"{ts}  {rec['level'].upper():5s}  {rec['src']:7s}  {rec['text']}"


class ActivityLog:
    def __init__(self, maxlen=MAX_LINES):
        self.lines = collections.deque(maxlen=maxlen)
        self.seq = 0
        self.lock = threading.Lock()
        self._file = None
        self.file_path = None

    def add(self, text, level="info", src="engine"):
        level = level if level in LEVELS else "info"
        with self.lock:
            self.seq += 1
            rec = dict(seq=self.seq, t=time.time(), level=level, src=src, text=str(text).rstrip())
            self.lines.append(rec)
            if self._file is not None:
                try:
                    self._file.write(fmt(rec) + "\n")
                    self._file.flush()
                except OSError:
                    self._file = None
        return rec

    def since(self, seq=0, limit=2000):
        with self.lock:
            out = [r for r in self.lines if r["seq"] > seq]
            return out[-limit:], self.seq

    def text(self):
        with self.lock:
            return "\n".join(fmt(r) for r in self.lines) + "\n"

    # --- per-run files
    def open_run_file(self, folder):
        """Start writing every new line to a fresh file for this indexing run; keep the newest KEEP_RUN_FILES."""
        self.close_run_file()
        try:
            os.makedirs(folder, exist_ok=True)
            path = os.path.join(folder, time.strftime("ingest-%Y%m%d-%H%M%S.log"))
            f = open(path, "a", encoding="utf-8")
        except OSError:
            return None
        with self.lock:
            self._file, self.file_path = f, path
        for old in sorted(glob.glob(os.path.join(folder, "ingest-*.log")))[:-KEEP_RUN_FILES]:
            try:
                os.remove(old)
            except OSError:
                pass
        return path

    def close_run_file(self):
        with self.lock:
            f, self._file = self._file, None
        if f is not None:
            try:
                f.close()
            except OSError:
                pass

    def load_previous(self, folder, n=400):
        """On start-up: the end of the newest run file, so the last run's story survives a restart or a crash."""
        files = sorted(glob.glob(os.path.join(folder, "ingest-*.log")))
        if not files:
            return
        try:
            with open(files[-1], encoding="utf-8", errors="replace") as f:
                tail = collections.deque(f, maxlen=n)
        except OSError:
            return
        self.add(f"--- the previous indexing run ({os.path.basename(files[-1])}) ---", src="engine")
        for line in tail:
            line = line.rstrip("\n")
            if line:
                self.add(line, level="warn" if "  WARN " in line else "error" if "  ERROR " in line else "info",
                         src="earlier")
        self.add("--- end of the previous run ---", src="engine")


class LogHandler(logging.Handler):
    """Python `logging` records into the activity log: warnings and errors from anywhere, info from roamengine."""

    def __init__(self, log):
        super().__init__(level=logging.INFO)
        self.log = log

    def emit(self, record):
        if record.levelno < logging.WARNING and not record.name.startswith("roamengine"):
            return
        try:
            msg = record.getMessage()
            if record.exc_info:
                msg += f" ({record.exc_info[0].__name__}: {record.exc_info[1]})"
            level = "error" if record.levelno >= logging.ERROR else "warn" if record.levelno >= logging.WARNING else "info"
            self.log.add(msg, level=level, src="engine")
        except Exception:  # noqa: BLE001
            pass
