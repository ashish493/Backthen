"""The ingest worker must start while the engine's stdin is a pipe that a thread is reading.

Under the desktop app the engine runs with --exit-with-parent: the app holds the engine's stdin (a pipe) open and a
thread blocks reading it. A worker that inherited that pipe hung at Python start-up on Windows, so indexing from the
installed app never began (phase "starting" for ever). This runs the engine side the same way and indexes an empty
folder, which finishes in seconds once the worker starts."""
import os
import subprocess
import sys
import textwrap
import threading

import pytest

CHILD = textwrap.dedent("""
    import sys, threading, time
    from roamengine.ingest_manager import IngestManager
    threading.Thread(target=lambda: sys.stdin.read(), daemon=True).start()   # as server.py --exit-with-parent
    time.sleep(0.3)
    lib, src = sys.argv[1], sys.argv[2]
    m = IngestManager(lib)
    m.start([src], storage="ssd")
    t = time.time()
    while m.status().get("running") and time.time() - t < 60:
        time.sleep(0.2)
    st = m.status()
    print("RUNNING" if st.get("running") else "DONE", st.get("phase"), st.get("error"))
    sys.stdout.flush()
    import os; os._exit(0)
""")


@pytest.mark.skipif(os.name != "nt", reason="the inherited-pipe hang is specific to Windows")
def test_worker_starts_with_engine_stdin_held_open(tmp_path):
    lib, src = tmp_path / "lib", tmp_path / "src"
    lib.mkdir()
    src.mkdir()
    # stdin stays open while the child works, as the app holds it (communicate() would close it at once, and the
    # stdin read would end before the worker starts).
    p = subprocess.Popen([sys.executable, "-c", CHILD, str(lib), str(src)], stdin=subprocess.PIPE,
                         stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    lines = []
    reader = threading.Thread(target=lambda: lines.append(p.stdout.readline()), daemon=True)
    reader.start()
    reader.join(timeout=120)
    p.kill()
    p.wait()
    assert lines and lines[0].startswith("DONE"), lines
