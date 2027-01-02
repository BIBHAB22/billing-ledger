// Payments: our records reconciled with the provider's (GET /v1/reconciliation).
// Every difference comes with the system's own explanation and next action.
import { useEffect, useState } from "react";
import { api, ApiError, money, shortId } from "./api";
import { ExportMenu } from "./ExportMenu";
import { Icon } from "./Icon";

interface Item {
  category: string;
  severity: "ok" | "info" | "pending" | "error";
  explanation: string;
  action: string;
  payment_id: string | null;
  charge_id: string | null;
  local_status: string | null;
  provider_status: string | null;
  local_amount: string | null;
  provider_amount: string | null;
  provider_calls: number;
}
interface Report { summary: Record<string, number>; errors: number; pending: number; differences: Item[] }

export function PaymentsPage() {
  const [r, setR] = useState<Report | null>(null);
  const [error, setError] = useState<{ provider: boolean; text: string; ours: Record<string, number> | null } | null>(null);
  const [loading, setLoading] = useState(false);
  const [checked, setChecked] = useState<Date | null>(null);
  const load = () => {
    setLoading(true);
    // Keep the previous result on screen while retrying; only the outcome replaces it.
    api<Report>("/v1/reconciliation").then((rep) => { setR(rep); setError(null); }, (e) => {
      setR(null);
      setError({ provider: e instanceof ApiError && e.body?.error === "provider_unavailable",
                 text: e instanceof Error ? e.message : String(e),
                 ours: e instanceof ApiError ? e.body?.ours ?? null : null });
    }).finally(() => {
      setLoading(false);
      setChecked(new Date());
    });
  };
  useEffect(load, []);

  const total = r ? Object.values(r.summary).reduce((a, b) => a + b, 0) : 0;
  return (
    <div className="payments">
      <header className="pagehead row between">
        <div>
          <h1>Payments</h1>
          <p className="muted">Our payment records reconciled with the payment provider's, now.</p>
        </div>
        <div className="row">
          <ExportMenu dataset="payments" note="Every payment with its status, attempts and provider charge id." />
          <button onClick={load} disabled={loading}>{loading ? "Reconciling…" : "Reconcile again"}</button>
        </div>
      </header>
      {error && (
        <section className="card danger-zone" role="alert">
          <h2><Icon name="bolt" size={16} /> {error.provider ? "The payment provider can't be reached" : "Reconciliation failed"}</h2>
          <p>{error.provider
            ? "Reconciling compares our payments with the provider's records, so it needs the provider running. Payments already recorded are safe; this only affects the comparison."
            : error.text}</p>
          {error.provider && (
            <p className="muted small">Running the backend yourself? Start the simulated provider with <code>make dev-provider</code>.
              With Docker (<code>make up</code>) it starts automatically.</p>
          )}
          {error.ours && (
            <div className="ours">
              <strong>Our side meanwhile:</strong>{" "}
              {Object.keys(error.ours).length === 0 ? "no payments recorded for this organisation."
                : Object.entries(error.ours).map(([k, n]) => `${n.toLocaleString()} ${k}`).join(" · ")}
            </div>
          )}
          <div className="row">
            <button onClick={load} disabled={loading}>{loading ? "Trying…" : "Try again"}</button>
            {checked && !loading && (
              <span className="muted small">Still unreachable · last checked {checked.toLocaleTimeString()}</span>
            )}
          </div>
        </section>
      )}
      {r && (
        <>
          {checked && <p className="muted small">Reconciled at {checked.toLocaleTimeString()}.</p>}
          <section className="kpis">
            <Tile icon="payments" label="Payments checked" value={total.toLocaleString()} tone="violet" />
            <Tile icon="shield" label="Matched" value={(r.summary.matched ?? 0) + (r.summary.matched_retried ?? 0)} tone="teal" />
            <Tile icon="clock" label="Waiting for an answer" value={r.pending} tone="amber" />
            <Tile icon="bolt" label="Need attention" value={r.errors} tone={r.errors ? "red" : "blue"} />
          </section>
          <section className="card">
            <h2>By category</h2>
            <ul className="cats">
              {Object.entries(r.summary).sort((a, b) => b[1] - a[1]).map(([k, n]) => (
                <li key={k}><span>{k.replace(/_/g, " ")}</span><strong className="num">{n.toLocaleString()}</strong></li>
              ))}
              {total === 0 && <li className="muted">No payments yet for this tenant.</li>}
            </ul>
          </section>
          <section className="card grow">
            <h2>Differences</h2>
            {r.differences.length === 0
              ? <p className="ok"><Icon name="shield" size={16} /> Every payment matches the provider.</p>
              : (
                <table className="lines">
                  <thead><tr><th>Category</th><th>Payment</th><th>Ours</th><th>Provider</th><th className="num">Calls</th><th>Explanation</th></tr></thead>
                  <tbody>
                    {r.differences.map((d, i) => (
                      <tr key={i}>
                        <td><span className={`badge sev-${d.severity}`}>{d.severity}</span> {d.category.replace(/_/g, " ")}</td>
                        <td className="mono">{shortId(d.payment_id) || shortId(d.charge_id)}</td>
                        <td>{d.local_status ?? "—"} {d.local_amount && money(d.local_amount)}</td>
                        <td>{d.provider_status ?? "—"} {d.provider_amount && money(d.provider_amount)}</td>
                        <td className="num">{d.provider_calls}</td>
                        <td>{d.explanation} <span className="muted">{d.action}</span></td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              )}
          </section>
        </>
      )}
    </div>
  );
}

function Tile({ icon, label, value, tone }: { icon: string; label: string; value: number | string; tone: string }) {
  return (
    <article className={`kpi t-${tone}`}>
      <span className="kicon"><Icon name={icon} /></span>
      <div className="klabel">{label}</div>
      <div className="kvalue num">{value}</div>
    </article>
  );
}
