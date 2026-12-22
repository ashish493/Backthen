import { useEffect, useRef, useState } from "react";
import { revealItemInDir } from "@tauri-apps/plugin-opener";
import { api, inTauri, type LogLine } from "./api";
import { Icon } from "./components";

const MAX_LINES = 3000;
const POLL_OPEN_MS = 1500;
const POLL_CLOSED_MS = 4000;

const hhmmss = (t: number) => new Date(t * 1000).toLocaleTimeString(undefined, { hour12: false });

/** Always-available activity log, bottom right: what the engine and the indexer are doing right now (model download,
 *  files found, progress, machine load, warnings and errors). Expand it to read; Download saves the whole log as a
 *  text file to share when something goes wrong. Lines come from the engine (`/api/logs`), which also keeps each
 *  indexing run in the library's `logs` folder. */
export function LogPanel() {
  const [open, setOpen] = useState(false);
  const [lines, setLines] = useState<LogLine[]>([]);
  const [unseenErr, setUnseenErr] = useState(false);
  const [busy, setBusy] = useState(false);
  const [saved, setSaved] = useState<string | null>(null);
  const [failed, setFailed] = useState<string | null>(null);
  const last = useRef(0);
  const body = useRef<HTMLDivElement>(null);
  const stick = useRef(true);                        // follow new lines while scrolled to the bottom
  const openRef = useRef(open);
  openRef.current = open;

  useEffect(() => {
    let alive = true;
    let timer: number | undefined;
    const poll = async () => {
      try {
        const r = await api.logs(last.current);
        if (!alive) return;
        if (r.last < last.current) last.current = 0;  // the engine restarted: start over
        if (r.lines.length) {
          last.current = r.lines[r.lines.length - 1].seq;
          setLines((old) => [...old, ...r.lines].slice(-MAX_LINES));
          if (!openRef.current && r.lines.some((l) => l.level === "error")) setUnseenErr(true);
        }
      } catch { /* engine busy or restarting: try again on the next tick */ }
      if (alive) timer = window.setTimeout(poll, openRef.current ? POLL_OPEN_MS : POLL_CLOSED_MS);
    };
    poll();
    return () => { alive = false; window.clearTimeout(timer); };
  }, []);

  useEffect(() => {                                  // keep the newest line in view
    const el = body.current;
    if (open && el && stick.current) el.scrollTop = el.scrollHeight;
  }, [lines, open]);

  const download = async () => {
    setBusy(true); setSaved(null); setFailed(null);
    try {
      if (inTauri()) {
        const { path } = await api.logExport();
        setSaved(path);
        revealItemInDir(path).catch(() => {});
      } else {
        const { text, name } = await api.logText();
        const url = URL.createObjectURL(new Blob([text], { type: "text/plain" }));
        const a = document.createElement("a");
        a.href = url; a.download = name;
        document.body.appendChild(a); a.click(); a.remove();
        setTimeout(() => URL.revokeObjectURL(url), 1000);
        setSaved(name);
      }
    } catch (e) {
      setFailed(String((e as Error).message || e));
    } finally {
      setBusy(false);
    }
  };

  const recent = lines.length ? lines[lines.length - 1] : null;
  const active = !!recent && Date.now() / 1000 - recent.t < 15 && recent.src === "ingest";

  if (!open) {
    return (
      <button className={`logpill ${unseenErr ? "err" : active ? "live" : ""}`} title="Show the activity log"
        onClick={() => { setOpen(true); setUnseenErr(false); stick.current = true; }}>
        <span className="dot" /><Icon.logs />Logs
      </button>
    );
  }

  return (
    <section className="logpanel" role="log" aria-label="Activity log">
      <header>
        <div className="logtitle"><span className={`dot ${active ? "live" : ""}`} />Activity log</div>
        <div className="logactions">
          <button className="btn" disabled={busy || !lines.length} onClick={download} title="Save the whole log as a text file">
            <Icon.download />{busy ? "Saving…" : "Download"}
          </button>
          <button className="btn icon" onClick={() => setOpen(false)} title="Hide the log" aria-label="Hide the log"><Icon.close /></button>
        </div>
      </header>
      <div className="logbody" ref={body}
        onScroll={(e) => { const el = e.currentTarget; stick.current = el.scrollHeight - el.scrollTop - el.clientHeight < 24; }}>
        {lines.length === 0 && <div className="logempty">Nothing yet. Indexing, the model download and any errors will show up here.</div>}
        {lines.map((l) => (
          <div key={l.seq} className={`logline ${l.level} src-${l.src}`}>
            <span className="logtime">{hhmmss(l.t)}</span>
            <span className="logtext">{l.text}</span>
          </div>
        ))}
      </div>
      <footer className="hint">
        {failed ? <span className="error">Could not save the log: {failed}</span>
          : saved ? <>Saved: <span className="mono">{saved}</span></>
          : <>Shows what indexing is doing. Download it to share when something looks stuck; it lists the folders you chose, not your photos.</>}
      </footer>
    </section>
  );
}
