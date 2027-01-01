// Period close: start one, watch it live.
//
// Live progress survives a page refresh and a lost connection:
//  - the run id is in the URL (#/close/<id>), so a refresh reopens it;
//  - the last state seen is kept in localStorage and shown at once;
//  - the stream reconnects with backoff (1, 2, 4 ... 10 s), immediately when the
//    browser comes back online, and says what it is doing meanwhile;
//  - every event carries the full state from the database, so nothing needs
//    replaying after a reconnect, whichever API process answers.
import { useEffect, useRef, useState } from "react";
import { api, ApiError, BASE, getKey, shortId, when, type CloseRun } from "./api";

type Conn =
  | { state: "connecting" }
  | { state: "live" }
  | { state: "reconnecting"; attempt: number; inSeconds: number; reason: string }
  | { state: "degraded"; detail: string }
  | { state: "offline" }
  | { state: "ended" };

function useCloseStream(runId: string | null) {
  const [run, setRun] = useState<CloseRun | null>(() =>
    runId ? JSON.parse(localStorage.getItem(`close:${runId}`) ?? "null") : null);
  const [conn, setConn] = useState<Conn>({ state: "connecting" });
  const [lastEvent, setLastEvent] = useState<number | null>(null);

  useEffect(() => {
    if (!runId) return;
    setRun(JSON.parse(localStorage.getItem(`close:${runId}`) ?? "null"));
    let stopped = false;
    let attempt = 0;
    let abort: AbortController | null = null;
    let timer: number | undefined;
    let wake: (() => void) | null = null;

    const sleep = (s: number) => new Promise<void>((r) => { wake = r; timer = window.setTimeout(r, s * 1000); });
    const onOnline = () => { attempt = 0; if (timer) clearTimeout(timer); wake?.(); };
    const onOffline = () => { setConn({ state: "offline" }); abort?.abort(); };
    window.addEventListener("online", onOnline);
    window.addEventListener("offline", onOffline);

    (async () => {
      while (!stopped) {
        if (!navigator.onLine) { setConn({ state: "offline" }); await sleep(30); continue; }
        setConn(attempt ? { state: "reconnecting", attempt, inSeconds: 0, reason: "connecting" } : { state: "connecting" });
        abort = new AbortController();
        let ended = false;
        let reason = "connection closed";
        try {
          const res = await fetch(`${BASE}/events/close-runs/${runId}`,
            { headers: { Authorization: `Bearer ${getKey()}` }, signal: abort.signal });
          if (!res.ok || !res.body) throw new Error(`HTTP ${res.status}`);
          const reader = res.body.getReader();
          const decoder = new TextDecoder();
          let buf = "";
          for (;;) {
            const { value, done } = await reader.read();
            if (done) break;
            buf += decoder.decode(value, { stream: true });
            let cut: number;
            while ((cut = buf.indexOf("\n\n")) >= 0) {
              const block = buf.slice(0, cut);
              buf = buf.slice(cut + 2);
              const ev = /^event: (.*)$/m.exec(block)?.[1];
              const data = /^data: (.*)$/m.exec(block)?.[1];
              if (!ev || !data) continue;                  // retry: / keep-alive comments
              attempt = 0;
              setLastEvent(Date.now());
              if (ev === "progress") {
                const r = JSON.parse(data) as CloseRun;
                setRun(r);
                localStorage.setItem(`close:${runId}`, data);
                setConn({ state: "live" });
                if (r.status !== "running") ended = true;
              } else if (ev === "degraded") {
                setConn({ state: "degraded", detail: JSON.parse(data).detail });
              } else if (ev === "error") {
                setConn({ state: "ended" });
                ended = true;
              }
            }
          }
        } catch (e) {
          reason = e instanceof Error ? e.message : String(e);
        }
        if (ended) { setConn({ state: "ended" }); break; }
        if (stopped) break;
        attempt += 1;
        const wait = Math.min(10, 2 ** (attempt - 1)) * (0.8 + Math.random() * 0.4);
        setConn({ state: "reconnecting", attempt, inSeconds: Math.round(wait), reason });
        await sleep(wait);
      }
    })();

    return () => {
      stopped = true;
      abort?.abort();
      if (timer) clearTimeout(timer);
      window.removeEventListener("online", onOnline);
      window.removeEventListener("offline", onOffline);
    };
  }, [runId]);

  return { run, conn, lastEvent };
}

export function ClosePage({ runId, openRun }: { runId: string | null; openRun: (id: string | null) => void }) {
  const [runs, setRuns] = useState<CloseRun[]>([]);
  const [month, setMonth] = useState(() => {
    const d = new Date();
    d.setUTCDate(1);
    d.setUTCMonth(d.getUTCMonth() - 1);
    return d.toISOString().slice(0, 7);
  });
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const refresh = () => api<{ runs: CloseRun[] }>("/v1/close-runs").then((r) => setRuns(r.runs), () => undefined);
  useEffect(() => { void refresh(); }, [runId]);

  const start = async (e: React.FormEvent) => {
    e.preventDefault();
    setBusy(true);
    setError(null);
    try {
      const run = await api<CloseRun>(`/v1/periods/${month}-01/close`, { method: "POST" });
      openRun(run.id);
    } catch (err) {
      setError(err instanceof ApiError ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="close">
      <header className="pagehead"><h1>Period close</h1>
        <p className="muted">Close a month: one invoice per customer, resumable after any crash, recalculable.</p></header>
      <section className="card">
        <h2>Close a month</h2>
        <form onSubmit={start} className="toolbar">
          <label>Month <input type="month" value={month} onChange={(e) => setMonth(e.target.value)} required /></label>
          <button disabled={busy}>{busy ? "Starting…" : "Start close"}</button>
          <span className="muted">Starting twice is safe: the same run comes back.</span>
        </form>
        {error && <div className="error">{error}</div>}
      </section>
      {runId && <LiveRun runId={runId} onDone={refresh} />}
      <section className="card grow">
        <h2>Recent closes</h2>
        <table className="lines">
          <thead><tr><th>Month</th><th>Status</th><th>Progress</th><th>Started</th><th>Finished</th><th /></tr></thead>
          <tbody>
            {runs.map((r) => (
              <tr key={r.id} className={r.id === runId ? "open" : ""}>
                <td>{r.month.slice(0, 7)}</td>
                <td><span className={`badge s-${r.status}`}>{r.status}</span></td>
                <td className="num">{r.customers_done.toLocaleString()} / {r.customers_total.toLocaleString()}</td>
                <td>{when(r.started_at)}</td>
                <td>{when(r.finished_at)}</td>
                <td><button className="link" onClick={() => openRun(r.id)}>watch</button></td>
              </tr>
            ))}
            {runs.length === 0 && <tr><td colSpan={6} className="muted">No closes yet.</td></tr>}
          </tbody>
        </table>
      </section>
    </div>
  );
}

function LiveRun({ runId, onDone }: { runId: string; onDone: () => void }) {
  const { run, conn, lastEvent } = useCloseStream(runId);
  const [, tick] = useState(0);
  const [recalc, setRecalc] = useState<string | null>(null);
  const rate = useRef<{ t: number; done: number }[]>([]);

  useEffect(() => { const t = setInterval(() => tick((n) => n + 1), 1000); return () => clearInterval(t); }, []);
  useEffect(() => {
    if (!run) return;
    // Only live updates count toward the rate: the state restored from
    // localStorage after a reload is old, and would make a huge jump.
    if (conn.state === "live") rate.current = rate.current.concat({ t: Date.now(), done: run.customers_done }).slice(-20);
    if (run.status !== "running") onDone();
  }, [run?.customers_done, run?.status]); // eslint-disable-line react-hooks/exhaustive-deps

  const pct = run && run.customers_total ? (100 * run.customers_done) / run.customers_total : 0;
  const samples = rate.current;
  const span = samples.length > 1 ? (samples[samples.length - 1].t - samples[0].t) / 1000 : 0;
  const perSec = span >= 2 ? (samples[samples.length - 1].done - samples[0].done) / span : 0;
  const eta = run && perSec > 0 ? Math.round((run.customers_total - run.customers_done) / perSec) : null;
  const ago = lastEvent ? Math.round((Date.now() - lastEvent) / 1000) : null;

  return (
    <section className="card live" aria-live="polite">
      <header className="row">
        <h2>Close {run?.month.slice(0, 7) ?? ""} <span className="muted small">run {shortId(runId)}</span></h2>
        <ConnPill conn={conn} />
      </header>
      {!run && <p className="muted">Waiting for the first update…</p>}
      {run && (
        <>
          <div className="progress" role="progressbar" aria-valuemin={0} aria-valuemax={run.customers_total}
               aria-valuenow={run.customers_done}>
            <div style={{ width: `${pct}%` }} className={run.status} />
          </div>
          <p className="stats">
            <strong>{run.customers_done.toLocaleString()}</strong> of {run.customers_total.toLocaleString()} customers
            ({pct.toFixed(1)}%) · <span className={`badge s-${run.status}`}>{run.status}</span>
            {run.status === "running" && perSec >= 1 && <> · {perSec.toFixed(0)}/s · about {eta}s left</>}
            {ago !== null && <span className="muted"> · last update {ago}s ago</span>}
          </p>
          {run.status === "running" && ago !== null && ago > 20 && conn.state === "live" && (
            <p className="warn">No progress for {ago}s. If a worker crashed, another takes over when its 15 s lease expires.</p>
          )}
          {run.status === "done" && (
            <p>
              Finished {when(run.finished_at)}. Result hash <span className="mono">{run.result_hash?.slice(0, 16)}…</span>{" "}
              <button onClick={async () => {
                setRecalc("recalculating…");
                const r = await api<{ identical: boolean; detail: string }>(`/v1/close-runs/${runId}/recalculate`, { method: "POST" });
                setRecalc(r.identical ? "Recalculated: identical ✓" : `Recalculated: ${r.detail}`);
              }}>Recalculate</button> {recalc && <span className={recalc.includes("✓") ? "ok" : "muted"}>{recalc}</span>}
            </p>
          )}
          {run.error && <p className="error">{run.error}</p>}
        </>
      )}
    </section>
  );
}

function ConnPill({ conn }: { conn: Conn }) {
  const text = {
    connecting: "connecting…",
    live: "live",
    reconnecting: conn.state === "reconnecting"
      ? `connection lost (${conn.reason}); retry ${conn.attempt}${conn.inSeconds ? ` in ${conn.inSeconds}s` : ""}` : "",
    degraded: conn.state === "degraded" ? `server: ${conn.detail}` : "",
    offline: "you are offline; will reconnect when back",
    ended: "finished",
  }[conn.state];
  return <span className={`pill p-${conn.state}`} role="status">{text}</span>;
}
