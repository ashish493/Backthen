"""Run one RoamIngest job and stream its progress as JSON lines on stdout (used by the engine's IngestManager).

Usage: python -m roamengine.ingest_worker '<json IngestConfig fields>'
Killing this process at any time is safe: RoamIngest commits per file and the next run resumes.
"""
import json
import os
import sys
import time


def main():
    cfg = json.loads(sys.argv[1])
    from roamingest.config import IngestConfig
    from roamingest.pipeline import Ingestor
    out = sys.stdout

    def emit(ev):
        ev["t"] = round(time.time(), 3)
        out.write(json.dumps(ev) + "\n")
        out.flush()

    from roamingest.pipeline import IngestError
    keep = ("files_processed", "files_resumed_skipped", "files_moved", "files_missing", "unaccounted_files",
            "wall_s", "errors", "peak_rss_mib", "peak_vram_mib", "cancelled", "failure")
    class _LogLines:
        """RoamIngest's own log lines go to stderr, where the engine keeps them in the activity log. The final report
        (a multi-line JSON dump) is left out: its numbers arrive as the `report` event."""
        SAME_AS_EVENTS = ("discovered ", "loading the image model", "image model ready")   # the app words these

        def write(self, s):
            if s.strip() and not s.lstrip().startswith("{") and not s.strip().startswith(self.SAME_AS_EVENTS):
                sys.stderr.write(f"[ingest] {s.strip()}\n")
                sys.stderr.flush()

        def flush(self):
            pass

    import platform
    emit(dict(event="starting", python=platform.python_version(), pid=os.getpid()))
    try:
        rep = Ingestor(IngestConfig(**cfg, quiet=True), on_progress=emit, out=_LogLines()).run()
        emit(dict(event="report", **{k: rep.get(k) for k in keep}))
    except IngestError as e:                              # did not complete; what was saved is kept, a rerun resumes
        emit(dict(event="failed", error=str(e), report={k: (e.report or {}).get(k) for k in keep}))
        sys.exit(1)
    except Exception as e:  # noqa: BLE001
        emit(dict(event="failed", error=f"{type(e).__name__}: {e}"))
        sys.exit(1)


if __name__ == "__main__":
    main()
