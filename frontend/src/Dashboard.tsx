// Overview: every figure comes from the ledger (GET /v1/dashboard and the
// newest transactions). Nothing here is decorative data.
import { useEffect, useState } from "react";
import { api, money, moneyWhole, whenShort, type CloseRun, type LedgerSummary, type Txn, type TxnPage } from "./api";
import { AreaChart, Sparkline } from "./Charts";
import { Icon } from "./Icon";

interface Dash {
  currency: string | null;
  months: string[];
  series: { revenue: string[]; cash_in: string[]; invoices: number[] };
  balances: { cash: string; revenue: string; receivable: string };
  sealed_through: string | null;
  last_close: (Pick<CloseRun, "id" | "month" | "status" | "customers_done" | "customers_total" | "finished_at">) | null;
}

const MONTH_LONG = new Intl.DateTimeFormat(undefined, { month: "long", year: "numeric", timeZone: "UTC" });

export function Dashboard({ tenantName, go }: { tenantName: string; go: (hash: string) => void }) {
  const [range, setRange] = useState<12 | 24>(12);
  const [d, setD] = useState<Dash | null>(null);
  const [recent, setRecent] = useState<Txn[]>([]);
  const [showTable, setShowTable] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    api<Dash>("/v1/dashboard", { params: { months: 24 } }).then(setD, (e) => setError(String(e)));
    api<LedgerSummary>("/v1/ledger/summary").then(async (s) => {
      const page = await api<TxnPage>("/v1/ledger/transactions", { params: { from_seq: Math.max(1, s.head_seq - 5), limit: 6 } });
      setRecent(page.rows.reverse());
    }, () => undefined);
  }, []);

  if (error) return <div className="error">{error}</div>;
  if (!d) return <div className="muted pad">Loading overview…</div>;
  const cur = d.currency ?? "";
  const rev = d.series.revenue.map(Number), cash = d.series.cash_in.map(Number), inv = d.series.invoices;
  const last = d.months.length - 1;
  // The current month is still running; compare the last two complete months.
  const lastFull = last - 1;
  // Charts end at the last complete month: a month that has just begun would
  // read as a collapse. The table still lists it.
  const cut = (xs: number[]) => xs.slice(0, last).slice(-range);
  const chartMonths = d.months.slice(0, last).slice(-range);
  const collected = Number(d.balances.revenue) > 0 ? Number(d.balances.cash) / Number(d.balances.revenue) : 0;

  return (
    <div className="dash">
      <header className="pagehead row between">
        <div>
          <h1>Overview</h1>
          <p className="muted">{tenantName} · figures from the ledger, as recorded now</p>
        </div>
        <nav className="quick" aria-label="Quick actions">
          <button onClick={() => go("#/close")}><Icon name="close" size={16} /> Close month</button>
          <button onClick={() => go("#/payments")}><Icon name="payments" size={16} /> Reconcile</button>
          <button onClick={() => go("#/ledger")}><Icon name="ledger" size={16} /> Ledger</button>
          <button onClick={() => go("#/customers")}><Icon name="customers" size={16} /> Customers</button>
        </nav>
      </header>

      <section className="kpis" aria-label="Key figures">
        <Kpi icon="payments" tone="violet" label="Cash received" value={moneyWhole(d.balances.cash)} exact={money(d.balances.cash)}
             series={cut(cash)} change={delta(cash[lastFull], cash[lastFull - 1])}
             note={`${MONTH_LONG.format(new Date(d.months[lastFull]))}: ${money(cash[lastFull])}`} />
        <Kpi icon="invoice" tone="teal" label="Revenue billed" value={moneyWhole(d.balances.revenue)} exact={money(d.balances.revenue)}
             series={cut(rev)} change={delta(rev[lastFull], rev[lastFull - 1])}
             note={`${MONTH_LONG.format(new Date(d.months[lastFull]))}: ${money(rev[lastFull])}`} />
        <Kpi icon="ledger" tone="blue" label="Invoices posted" value={inv[lastFull].toLocaleString()}
             series={cut(inv)} change={delta(inv[lastFull], inv[lastFull - 1])}
             note={`in ${MONTH_LONG.format(new Date(d.months[lastFull]))}`} />
        <Kpi icon="clock" tone="amber" label="Receivable" value={moneyWhole(d.balances.receivable)} exact={money(d.balances.receivable)}
             series={cut(rev.map((r, i) => r - cash[i]))} change={null}
             note={`${(collected * 100).toFixed(1)}% of everything billed is collected`} />
      </section>

      <div className="dashgrid">
        <section className="card chartcard" aria-label="Revenue overview">
          <header className="row between">
            <h2>Revenue by month</h2>
            <div className="seg small" role="radiogroup" aria-label="Range">
              {([12, 24] as const).map((n) => (
                <button key={n} role="radio" aria-checked={range === n} className={range === n ? "on" : ""}
                        onClick={() => setRange(n)}>{n} months</button>
              ))}
              <button className="link" onClick={() => setShowTable(!showTable)}>{showTable ? "Chart" : "Table"}</button>
            </div>
          </header>
          {showTable ? (
            <div className="scroll-area"><table className="lines">
              <thead><tr><th>Month</th><th className="num">Revenue</th><th className="num">Cash received</th><th className="num">Invoices</th></tr></thead>
              <tbody>
                {d.months.slice(-range).map((m, i) => {
                  const k = d.months.length - range + i;
                  return <tr key={m}><td>{MONTH_LONG.format(new Date(m))}</td><td className="num">{money(rev[k])}</td>
                    <td className="num">{money(cash[k])}</td><td className="num">{inv[k].toLocaleString()}</td></tr>;
                })}
              </tbody>
            </table></div>
          ) : <AreaChart months={chartMonths} values={cut(rev)} currency={cur} fill />}
          <p className="muted small">Revenue by the month it is effective, up to the last complete month
            ({MONTH_LONG.format(new Date(d.months[lastFull]))}). So far in {MONTH_LONG.format(new Date(d.months[last]))}: {money(rev[last])}.</p>
        </section>

        <div className="dash-side">
        <section className="card recent" aria-label="Recent transactions">
          <header className="row between">
            <h2>Recent transactions</h2>
            <button className="link" onClick={() => go("#/ledger")}>View all <Icon name="arrow" size={14} /></button>
          </header>
          <ul className="activity">
            {recent.map((t) => {
              const amount = t.entries.reduce((s, [, , a]) => (Number(a) > 0 ? s + Number(a) : s), 0);
              const inflow = t.entries.some(([code, , a]) => code === "CASH" && Number(a) > 0);
              return (
                <li key={t.seq}>
                  <span className={`dot k-${t.kind}`}><Icon name={t.kind === "invoice" ? "invoice" : t.kind === "receipt" || t.kind === "payment" ? "payments" : "ledger"} size={16} /></span>
                  <span className="what">
                    <strong>{label(t)}</strong>
                    <span className="muted small">seq {t.seq.toLocaleString()} · {whenShort(t.recorded_at)}</span>
                  </span>
                  <span className={"num " + (inflow ? "pos" : "")}>{inflow ? "+" : ""}{money(amount)}</span>
                </li>
              );
            })}
          </ul>
        </section>

        <section className="card" aria-label="Collection">
          <h2>Collection</h2>
          <Meter label="Collected of billed" value={collected} text={`${(collected * 100).toFixed(1)}%`} />
          <dl className="facts compact">
            <dt>Billed</dt><dd className="num">{money(d.balances.revenue)}</dd>
            <dt>Collected</dt><dd className="num">{money(d.balances.cash)}</dd>
            <dt>Outstanding</dt><dd className="num strong">{money(d.balances.receivable)}</dd>
          </dl>
          {d.last_close && (
            <p className="muted small">Last close: {d.last_close.month.slice(0, 7)} · {d.last_close.status}
              {" "}({d.last_close.customers_done.toLocaleString()}/{d.last_close.customers_total.toLocaleString()})</p>
          )}
        </section>

        </div>
      </div>
    </div>
  );
}

function Kpi({ icon, tone, label, value, exact, series, change, note }: {
  icon: string; tone: string; label: string; value: string; exact?: string; series: number[]; change: number | null; note: string;
}) {
  return (
    <article className={`kpi t-${tone}`}>
      <div className="row between">
        <span className="kicon"><Icon name={icon} /></span>
        <Sparkline values={series} label={`${label}, last ${series.length} months`} />
      </div>
      <div className="klabel">{label}</div>
      <div className="kvalue num" title={exact}>{value}</div>
      <div className="knote">
        {change !== null && Number.isFinite(change) && (
          <span className={change >= 0 ? "up" : "down"}>
            <Icon name={change >= 0 ? "up" : "down"} size={12} /> {Math.abs(change).toFixed(1)}% vs previous month
          </span>
        )}
        <span className="muted">{note}</span>
      </div>
    </article>
  );
}

function Meter({ label, value, text }: { label: string; value: number; text: string }) {
  return (
    <div className="meter" role="meter" aria-label={label} aria-valuemin={0} aria-valuemax={100} aria-valuenow={Math.round(value * 100)}>
      <div className="row between"><span className="muted">{label}</span><strong>{text}</strong></div>
      <div className="track"><div style={{ width: `${Math.min(100, value * 100)}%` }} /></div>
    </div>
  );
}

function delta(now: number, before: number): number | null {
  return before ? ((now - before) / Math.abs(before)) * 100 : null;
}

function label(t: Txn): string {
  if (t.kind === "invoice") return `Invoice ${t.memo.number ?? ""}`.trim();
  if (t.kind === "receipt") return "Bank receipt";
  if (t.kind === "payment") return "Card payment";
  return t.kind;
}
