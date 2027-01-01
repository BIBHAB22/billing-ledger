// Drill-down: invoice total -> each line -> the price applied -> the usage
// events behind the line.
import { useEffect, useState } from "react";
import { api, money, shortId, when, whenShort } from "./api";

interface Line {
  line_no: number;
  description: string;
  kind: string;
  meter: string | null;
  quantity: string;
  unit_price: string;
  exact_amount: string;
  amount: string;
  service_month: string | null;
  price_version_id: string | null;
  tier_index: number | null;
  effective_from: string | null;
  price_recorded_at: string | null;
  tiers: { up_to: string | null; unit_price: string }[] | null;
}

interface Invoice {
  id: string;
  customer_id: string;
  fy: number;
  number: number;
  kind: string;
  period_month: string | null;
  total: string;
  currency: string;
  issued_at: string;
  close_run_id: string | null;
  request_key: string;
}

interface UsageRow {
  event_id: string;
  revision: number;
  billed_quantity: string;
  event_quantity: string;
  occurred_at: string;
  received_at: string;
  original_month: string;
  meter: string;
}

export function InvoicePanel({ id, onCustomer }: { id: string; onCustomer: (id: string) => void }) {
  const [data, setData] = useState<{ invoice: Invoice; lines: Line[] } | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [open, setOpen] = useState<number | null>(null);

  useEffect(() => {
    setData(null);
    setOpen(null);
    api<{ invoice: Invoice; lines: Line[] }>(`/v1/invoices/${id}`).then(setData, (e) => setError(String(e)));
  }, [id]);

  if (error) return <div className="error">{error}</div>;
  if (!data) return <div className="muted">Loading invoice…</div>;
  const { invoice: inv, lines } = data;
  const sum = lines.reduce((s, l) => s + Math.round(Number(l.amount) * 100), 0);
  const adds = sum === Math.round(Number(inv.total) * 100);

  return (
    <section className="drill" aria-label={`Invoice ${inv.fy}-${inv.number}`}>
      <h3>Invoice {inv.fy}-{String(inv.number).padStart(6, "0")} <span className="badge">{inv.kind}</span></h3>
      <dl className="facts">
        <dt>Total</dt><dd className="num strong">{money(inv.total)} {inv.currency}</dd>
        <dt>Customer</dt><dd><button className="link" onClick={() => onCustomer(inv.customer_id)}>{shortId(inv.customer_id)}</button></dd>
        <dt>Period</dt><dd>{inv.period_month?.slice(0, 7) ?? "—"}</dd>
        <dt>Issued</dt><dd>{when(inv.issued_at)}</dd>
        <dt>Source</dt><dd>{inv.close_run_id ? `period close ${shortId(inv.close_run_id)}` : inv.request_key.split(":")[0]}</dd>
      </dl>
      <table className="lines">
        <thead>
          <tr><th>#</th><th>Line</th><th>Service</th><th className="num">Qty</th><th className="num">Unit</th><th className="num">Amount</th></tr>
        </thead>
        <tbody>
          {lines.map((l) => (
            <tr key={l.line_no} className={open === l.line_no ? "open" : ""}>
              <td>{l.line_no}</td>
              <td>
                <button className="link" aria-expanded={open === l.line_no}
                        onClick={() => setOpen(open === l.line_no ? null : l.line_no)}>{l.description}</button>
                {l.kind !== "usage" && <span className="badge">{l.kind}</span>}
              </td>
              <td>{l.service_month?.slice(0, 7) ?? ""}</td>
              <td className="num">{Number(l.quantity).toLocaleString()}</td>
              <td className="num">{Number(l.unit_price)}</td>
              <td className="num">{money(l.amount)}</td>
            </tr>
          ))}
        </tbody>
        <tfoot>
          <tr><td colSpan={5}>Lines {adds ? "add up to the total ✓" : "DO NOT add up to the total"}</td>
            <td className="num strong">{money(sum / 100)}</td></tr>
        </tfoot>
      </table>
      {open !== null && <LineDetail invoiceId={inv.id} line={lines.find((l) => l.line_no === open)!} />}
    </section>
  );
}

function LineDetail({ invoiceId, line }: { invoiceId: string; line: Line }) {
  const [events, setEvents] = useState<UsageRow[]>([]);
  const [next, setNext] = useState<string | null>("");
  const [loading, setLoading] = useState(false);

  const load = async (after: string) => {
    setLoading(true);
    const res = await api<{ events: UsageRow[]; next: string | null }>(
      `/v1/invoices/${invoiceId}/lines/${line.line_no}/usage`, { params: { after, limit: 100 } });
    setEvents((e) => (after ? e.concat(res.events) : res.events));
    setNext(res.next);
    setLoading(false);
  };
  useEffect(() => { void load(""); }, [invoiceId, line.line_no]); // eslint-disable-line react-hooks/exhaustive-deps

  return (
    <div className="linedetail">
      <h4>Price applied</h4>
      {line.tiers ? (
        <>
          <p className="muted">
            {line.meter} price version {shortId(line.price_version_id)}, effective from {line.effective_from},
            recorded {when(line.price_recorded_at)}. Exact amount before rounding: {line.exact_amount}.
          </p>
          <table className="tiers">
            <thead><tr><th>Tier</th><th>Up to (cumulative)</th><th className="num">Unit price</th></tr></thead>
            <tbody>
              {line.tiers.map((t, i) => (
                <tr key={i} className={i === line.tier_index ? "hit" : ""}>
                  <td>{i + 1}{i === line.tier_index ? " ← this line" : ""}</td>
                  <td>{t.up_to ?? "∞"}</td>
                  <td className="num">{t.unit_price}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </>
      ) : <p className="muted">Manual line: {line.quantity} × {line.unit_price}, no price version.</p>}

      <h4>Usage events</h4>
      {events.length === 0 && !loading && (
        <p className="muted">No event detail for this line{line.kind === "manual" ? " (manual line)" : " (imported history)"}.</p>
      )}
      {events.length > 0 && (
        <table className="events">
          <thead>
            <tr><th>Event</th><th>Occurred</th><th>Received</th><th className="num">Billed qty</th><th>Note</th></tr>
          </thead>
          <tbody>
            {events.map((e) => {
              const late = line.service_month && e.original_month !== line.service_month;
              return (
                <tr key={`${e.event_id}/${e.revision}`}>
                  <td className="mono">{e.event_id}{e.revision ? ` r${e.revision}` : ""}</td>
                  <td>{whenShort(e.occurred_at)}</td>
                  <td>{whenShort(e.received_at)}</td>
                  <td className="num">{e.billed_quantity}</td>
                  <td>{late ? `late, from ${e.original_month.slice(0, 7)}` : e.billed_quantity !== e.event_quantity ? "split across tiers" : ""}</td>
                </tr>
              );
            })}
          </tbody>
        </table>
      )}
      {next && <button disabled={loading} onClick={() => load(next)}>{loading ? "Loading…" : "More events"}</button>}
    </div>
  );
}
