// Ledger explorer with filters, time view and drill-down.
import { useCallback, useEffect, useMemo, useState } from "react";
import { api, money, shortId, when, whenShort, type Filters, type LedgerSummary, type Txn } from "./api";
import { InvoicePanel } from "./InvoicePanel";
import { useLedger } from "./useLedger";
import { VirtualRows } from "./VirtualRows";

const ROW = 30;
const KINDS = ["", "invoice", "receipt", "payment", "adjustment"];
const ACCOUNTS = ["", "AR", "REVENUE", "CASH"];

interface Props {
  asOf: string | null;
  setAsOf: (v: string | null) => void;
  filters: Filters;
  setFilters: (f: Filters) => void;
  openCustomer: (id: string) => void;
  title: string;
  jumpToSeq: number | null;
}

export function LedgerPage({ asOf, setAsOf, filters, setFilters, openCustomer, title, jumpToSeq }: Props) {
  const [summary, setSummary] = useState<LedgerSummary | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [selected, setSelected] = useState<number | null>(null);
  const [opened, setOpened] = useState<Txn | null>(null);
  const [jump, setJump] = useState<{ index: number; nonce: number } | null>(null);
  const [goto, setGoto] = useState("");

  useEffect(() => {
    setSummary(null);
    api<LedgerSummary>("/v1/ledger/summary", { params: { as_of: asOf } }).then(setSummary, (e) => setError(String(e)));
  }, [asOf]);

  const visibleSeq = summary?.visible_seq ?? 0;
  // Opened from search with a transaction number: jump there once the size is known.
  useEffect(() => {
    if (jumpToSeq && visibleSeq && jumpToSeq <= visibleSeq) setJump({ index: jumpToSeq - 1, nonce: Date.now() });
  }, [jumpToSeq, visibleSeq]);
  const ledger = useLedger(visibleSeq, filters);
  useEffect(() => { setSelected(null); setOpened(null); }, [filters, asOf]);

  const open = useCallback((i: number) => {
    const t = ledger.row(i);
    if (t) setOpened(t);
  }, [ledger]);

  // Escape closes the detail panel and returns focus to the grid.
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape" && opened) {
        setOpened(null);
        (document.querySelector(".vviewport") as HTMLElement | null)?.focus();
      }
      if (e.key === "/" && !(e.target instanceof HTMLInputElement)) {
        e.preventDefault();
        (document.getElementById("filter-kind") as HTMLElement | null)?.focus();
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [opened]);

  const header = useMemo(() => (
    <>
      <span className="c-seq num">Seq</span><span className="c-date">Effective</span>
      <span className="c-rec">Recorded</span><span className="c-kind">Kind</span>
      <span className="c-ref">Reference</span><span className="c-entries">Entries</span>
      <span className="c-amt num">Amount</span>
    </>
  ), []);

  const renderRow = useCallback((i: number) => {
    const t = ledger.row(i);
    if (!t) {
      return ledger.filtered && i >= ledger.total - 1 && !ledger.done
        ? <span className="loadingrow">Searching… scanned to seq {ledger.scannedTo.toLocaleString()} of {visibleSeq.toLocaleString()}</span>
        : <><span className="c-seq num muted">{ledger.filtered ? "" : (i + 1).toLocaleString()}</span><span className="skeleton" /></>;
    }
    const amount = t.entries.reduce((s, [, , a]) => (Number(a) > 0 ? s + Number(a) : s), 0);
    return (
      <>
        <span className="c-seq num">{t.seq.toLocaleString()}</span>
        <span className="c-date">{t.effective_date}</span>
        <span className="c-rec" title={when(t.recorded_at)}>{whenShort(t.recorded_at)}</span>
        <span className="c-kind"><span className={`badge k-${t.kind}`}>{t.kind}</span></span>
        <span className="c-ref">{t.memo.number ? `#${t.memo.number}` : `${t.ref_type ?? ""} ${shortId(t.ref_id)}`}</span>
        <span className="c-entries">
          {t.entries.map(([code, cust, amt], k) => (
            <span key={k} className={Number(amt) < 0 ? "cr" : "dr"}>
              {code}{cust ? `·${cust.slice(0, 4)}` : ""} {Number(amt) > 0 ? "+" : ""}{money(amt)}
            </span>
          ))}
        </span>
        <span className="c-amt num">{money(amount)}</span>
      </>
    );
  }, [ledger, visibleSeq]);

  const setFilter = (k: keyof Filters, v: string) => setFilters({ ...filters, [k]: v || undefined });
  const doGoto = (e: React.FormEvent) => {
    e.preventDefault();
    const n = parseInt(goto.replace(/[,\s]/g, ""), 10);
    if (n >= 1 && n <= visibleSeq) setJump({ index: n - 1, nonce: Date.now() });
  };

  if (error) return <div className="error">{error}</div>;
  const hidden = summary ? summary.head_seq - summary.visible_seq : 0;

  return (
    <div className="ledger">
      <header className="pagehead">
        <h1>{title}</h1>
        <p className="muted">{title === "Invoices" ? "Every invoice posting, newest at the end. Open one to drill down."
          : "Every ledger transaction, hash-chained and append-only."}</p>
      </header>
      <TimeBar asOf={asOf} setAsOf={setAsOf} summary={summary} hidden={hidden} />
      <form className="toolbar" onSubmit={doGoto} aria-label="Filters">
        <label>Kind <select id="filter-kind" value={filters.kind ?? ""} onChange={(e) => setFilter("kind", e.target.value)}>
          {KINDS.map((k) => <option key={k} value={k}>{k || "any"}</option>)}</select></label>
        <label>Account <select value={filters.account ?? ""} onChange={(e) => setFilter("account", e.target.value)}>
          {ACCOUNTS.map((k) => <option key={k} value={k}>{k || "any"}</option>)}</select></label>
        <label>Customer <input value={filters.customer_id ?? ""} placeholder="customer id" size={14}
                               onChange={(e) => setFilter("customer_id", e.target.value.trim())} /></label>
        <label>Effective <input type="date" value={filters.eff_from ?? ""} onChange={(e) => setFilter("eff_from", e.target.value)} /></label>
        <label>to <input type="date" value={filters.eff_to ?? ""} onChange={(e) => setFilter("eff_to", e.target.value)} /></label>
        {ledger.filtered
          ? <button type="button" onClick={() => setFilters({})}>Clear filters</button>
          : <label>Go to seq <input value={goto} onChange={(e) => setGoto(e.target.value)} size={10} inputMode="numeric" />
              <button type="submit">Go</button></label>}
        <span className="count">
          {ledger.filtered
            ? `${(ledger.total - (ledger.done ? 0 : 1)).toLocaleString()}${ledger.done ? "" : "+"} matches`
            : `${visibleSeq.toLocaleString()} transactions`}
        </span>
      </form>
      {ledger.error && <div className="error">{ledger.error}</div>}
      <div className={"split" + (opened ? " with-panel" : "")}>
        {summary
          ? <VirtualRows total={ledger.total} rowHeight={ROW} selected={selected} onSelect={setSelected} onOpen={open}
                         onRange={ledger.onRange} renderRow={renderRow} header={header} jumpTo={jump}
                         label="Ledger transactions. Arrow keys move, Enter opens, Escape closes." />
          : <div className="muted pad">Loading ledger…</div>}
        {opened && <TxnPanel txn={opened} onClose={() => setOpened(null)} openCustomer={openCustomer}
                             filterCustomer={(c) => setFilters({ customer_id: c })} />}
      </div>
      <p className="hint">↑ ↓ PgUp PgDn Home End to move · Enter to open · Esc to close · / for filters · drag the scrollbar to jump</p>
    </div>
  );
}

function TimeBar({ asOf, setAsOf, summary, hidden }: { asOf: string | null; setAsOf: (v: string | null) => void;
                                                       summary: LedgerSummary | null; hidden: number }) {
  const [day, setDay] = useState(new Date().toISOString().slice(0, 10));
  const local = asOf ? toLocalInput(asOf) : "";
  return (
    <section className={"timebar" + (asOf ? " past" : "")} aria-label="Time view">
      <div className="seg" role="radiogroup" aria-label="Point in time">
        <button role="radio" aria-checked={!asOf} className={!asOf ? "on" : ""} onClick={() => setAsOf(null)}>Now</button>
        <button role="radio" aria-checked={!!asOf} className={asOf ? "on" : ""}
                onClick={() => setAsOf(asOf ?? new Date(Date.now() - 30 * 86400e3).toISOString())}>As known at</button>
        <input type="datetime-local" value={local} aria-label="As known at"
               onChange={(e) => setAsOf(e.target.value ? new Date(e.target.value).toISOString() : null)} />
      </div>
      <div className="timeinfo">
        {asOf
          ? <>Showing the books as they stood at <strong>{when(asOf)}</strong>. {hidden.toLocaleString()} transactions recorded later are hidden.</>
          : summary && <>Current position: {summary.head_seq.toLocaleString()} transactions, last recorded {when(summary.last_recorded_at)}.</>}
      </div>
      <Balances day={day} setDay={setDay} asOf={asOf} />
    </section>
  );
}

function Balances({ day, setDay, asOf }: { day: string; setDay: (d: string) => void; asOf: string | null }) {
  const [vals, setVals] = useState<Record<string, { now: string; then?: string }>>({});
  useEffect(() => {
    let live = true;
    Promise.all(["REVENUE", "CASH"].map(async (code) => {
      const now = await api<{ balance: string }>(`/v1/accounts/${code}/balance`, { params: { on: day } });
      const then = asOf ? await api<{ balance: string }>(`/v1/accounts/${code}/balance`, { params: { on: day, as_of: asOf } }) : null;
      return [code, { now: now.balance, then: then?.balance }] as const;
    })).then((r) => live && setVals(Object.fromEntries(r)), () => undefined);
    return () => { live = false; };
  }, [day, asOf]);
  return (
    <div className="balances">
      <label>Balances on <input type="date" value={day} onChange={(e) => setDay(e.target.value)} /></label>
      {Object.entries(vals).map(([code, v]) => {
        const changed = asOf && v.then !== undefined && v.then !== v.now;
        return (
          <div key={code} className="bal">
            <span className="muted">{code}</span>
            {asOf && <span className="num">{money(v.then ?? 0)} <small>then</small></span>}
            <span className={"num" + (changed ? " changed" : "")}>{money(v.now)} <small>now</small></span>
          </div>
        );
      })}
    </div>
  );
}

function TxnPanel({ txn, onClose, openCustomer, filterCustomer }: {
  txn: Txn; onClose: () => void; openCustomer: (id: string) => void; filterCustomer: (id: string) => void;
}) {
  const invoiceId = txn.ref_type === "invoice" ? txn.ref_id : txn.memo.invoice_id ?? null;
  return (
    <aside className="panel" aria-label={`Transaction ${txn.seq}`}>
      <header>
        <h2>Transaction {txn.seq.toLocaleString()}</h2>
        <button onClick={onClose} aria-label="Close panel">✕</button>
      </header>
      <dl className="facts">
        <dt>Kind</dt><dd><span className={`badge k-${txn.kind}`}>{txn.kind}</span></dd>
        <dt>Effective</dt><dd>{txn.effective_date}</dd>
        <dt>Recorded</dt><dd>{when(txn.recorded_at)}</dd>
        <dt>Hash</dt><dd className="mono" title={txn.hash}>{txn.hash.slice(0, 16)}…</dd>
      </dl>
      <table className="lines">
        <thead><tr><th>Account</th><th>Customer</th><th className="num">Debit</th><th className="num">Credit</th></tr></thead>
        <tbody>
          {txn.entries.map(([code, cust, amt], k) => (
            <tr key={k}>
              <td>{code}</td>
              <td>{cust && <>
                <button className="link" onClick={() => openCustomer(cust)}>{shortId(cust)}</button>{" "}
                <button className="link small" onClick={() => filterCustomer(cust)}>filter</button></>}</td>
              <td className="num">{Number(amt) > 0 ? money(amt) : ""}</td>
              <td className="num">{Number(amt) < 0 ? money(-Number(amt)) : ""}</td>
            </tr>
          ))}
        </tbody>
      </table>
      {invoiceId
        ? <InvoicePanel id={invoiceId} onCustomer={openCustomer} />
        : <p className="muted">{txn.ref_type ?? "no reference"} {txn.ref_id}</p>}
    </aside>
  );
}

function toLocalInput(iso: string): string {
  const d = new Date(iso);
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`;
}
