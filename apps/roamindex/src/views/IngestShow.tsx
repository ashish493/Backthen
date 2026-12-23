import { useEffect, useRef, useState } from "react";
import { api, fmtBytes, fmtDuration, fmtInt, mediaUrl, type IngestStatus } from "../api";
import { Icon } from "../components";
import { useRotating } from "../nostalgia";

/** An indexed item, or (early) a newest file of the running index shown before anything is indexed. */
type Glimpse = { asset_id: string; media_type: string; capture_time: string | null; capture_time_is_utc: boolean; early?: number };

const srcOf = (g: Glimpse) => g.early != null ? mediaUrl("early", String(g.early)) : mediaUrl("thumb", g.asset_id);

const SLIDE_MS = 4500;          // each photo stays this long; the crossfade takes 1.2 s of it
const REFILL_MS = 20000;        // fetch a fresh random batch (includes what was indexed since)
const FIRST_MS = 3000;          // until the first photo exists, look this often (a new library starts empty)

/** 0.4% → "0.4%", 42.7% → "42%": a decimal only while the number would otherwise sit at 0. */
const pct = (f: number) => (f > 0 && f < 0.01 ? `${(100 * f).toFixed(1)}%` : `${Math.floor(100 * f)}%`);

const when = (g: Glimpse) => {
  if (!g.capture_time) return null;
  const d = new Date(g.capture_time_is_utc ? g.capture_time : g.capture_time + "Z");
  return d.toLocaleDateString(undefined, { month: "long", year: "numeric", timeZone: "UTC" });
};

/** Slideshow of random photos and video frames that are already indexed, shown while indexing runs,
 *  with nostalgic status words and the progress underneath. Thumbnails come from the library, so the
 *  slideshow never reads the source drive the indexer is busy with. Before the first file is indexed (the image
 *  model loads, or downloads on a new computer, for seconds to minutes) it shows a few of the newest files found
 *  instead: all fetched at once while the drive is idle, then reused, until indexed thumbnails exist. */
export function IngestShow({ ing }: { ing: IngestStatus }) {
  const [pool, setPool] = useState<Glimpse[]>([]);
  const [slides, setSlides] = useState<{ g: Glimpse; key: number }[]>([]);
  const next = useRef(0);
  // one phrase per photo: the phrase changes exactly when the next photo fades in. Before the first photo
  // exists, the phrases run on their own timer at the same pace.
  const idle = useRotating(undefined, slides.length ? 0 : SLIDE_MS);
  const step = slides.length ? slides[slides.length - 1].key : idle.tick;
  const word = idle.wordAt(step);

  useEffect(() => {
    let alive = true;
    let timer: number | undefined;
    let early = false;
    const loadEarly = () => api.earlyGlimpses(16).then((r) => {
      if (!alive || early || !r.items.length) return;
      early = true;
      const items = r.items.map((e) => ({ asset_id: "", media_type: e.media_type, capture_time: null,
                                          capture_time_is_utc: false, early: e.k }));
      items.forEach((g) => { new Image().src = srcOf(g); });   // read them now, while the drive is idle
      setPool((p) => (p.length && p[0].early == null ? p : items));
    }).catch(() => {});
    const load = () => api.glimpses(24)
      .then((r) => {
        if (alive && r.items.length) setPool(r.items);
        else if (alive && !early) loadEarly();
        return r.items.length;
      })
      .catch(() => 0)
      .then((n) => { if (alive) timer = window.setTimeout(load, n ? REFILL_MS : FIRST_MS); });
    load();
    return () => { alive = false; window.clearTimeout(timer); };
  }, []);

  useEffect(() => {
    if (!pool.length) return;
    const show = () => {
      const g = pool[next.current++ % pool.length];
      const img = new Image();                       // decode first, then fade in: no half-loaded frames
      img.onload = img.onerror = () => setSlides((s) => [...s.slice(-1), { g, key: next.current }]);
      img.src = srcOf(g);
    };
    if (!slides.length) show();
    const id = setInterval(show, SLIDE_MS);
    return () => clearInterval(id);
  }, [pool]); // eslint-disable-line react-hooks/exhaustive-deps

  // before any file can be indexed the image model is loaded, and on a new computer downloaded first (~600 MB):
  // show that instead of a bar stuck at 0%
  const m = ing.model && ing.model.state !== "ready" ? ing.model : null;
  // files found, but the indexing process is still starting up (its libraries load, then the model): no count yet
  const prep = !ing.model && !ing.committed && ing.total != null && ing.phase === "ingesting";
  const dl = m?.state === "downloading" && m.total ? Math.min(1, (m.done || 0) / m.total) : null;
  const frac = m ? (dl ?? 0) : ing.total ? Math.min(1, (ing.committed || 0) / ing.total) : 0;
  const known = m ? dl != null : !prep && ing.total != null;
  const cur = slides[slides.length - 1]?.g;
  return (
    <div className="ingestshow" aria-live="polite">
      {slides.map(({ g, key }, i) => (
        <div key={key} className={`slide ${i === slides.length - 1 ? "in" : "out"}`}>
          <img className="backdrop" src={srcOf(g)} alt="" />
          <img className="photo" src={srcOf(g)} alt="" />
        </div>
      ))}
      <div className="showshade" />
      {cur && (
        <div className="slidecap">
          {cur.media_type === "video" && <><Icon.play />From a video · </>}{cur.early != null ? "Just found" : when(cur) ?? "Undated"}
        </div>
      )}
      <div className="showinfo">
        <div className="showtop">
          <div key={step} className="nostalgia">{word}…</div>
          {known && <div className="showpct">{pct(frac)}</div>}
        </div>
        <div className={`showbar ${known ? "" : "scanning"}`} role="progressbar" aria-valuemin={0} aria-valuemax={100}
          aria-valuenow={known ? Math.floor(100 * frac) : undefined}>
          <div style={known ? { width: `${(100 * frac).toFixed(1)}%` } : undefined} />
        </div>
        <div className="showstats">
          {m?.state === "downloading"
            ? <>Downloading the search model, one time only{m.total ? `: ${fmtBytes(m.done || 0)} of ${fmtBytes(m.total)}` : m.done ? `: ${fmtBytes(m.done)}` : ""}
                {m.mb_s ? ` · ${m.mb_s.toFixed(1)} MB/s` : ""}{m.eta_s != null && ` · about ${fmtDuration(m.eta_s)} left`}
                {ing.total != null && ` · then ${fmtInt(ing.total)} files to index`}</>
            : m ? <>Loading the search model{ing.total != null && ` · ${fmtInt(ing.total)} files to index`}</>
            : prep ? <>Getting ready to index {fmtInt(ing.total!)} files</>
            : ing.total != null
            ? <>{fmtInt(ing.committed || 0)} of {fmtInt(ing.total)} files{ing.eta_s != null && ` · about ${fmtDuration(ing.eta_s)} left`}</>
            : "Looking through your folders"}
          {!pool.length && !m && <span> · your photos will appear here as they are indexed</span>}
        </div>
      </div>
    </div>
  );
}
