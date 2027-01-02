// Ledger explorer with filters, time view and drill-down.
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { api, money, shortId, when, whenShort, type Entry, type Filters, type LedgerSummary, type Txn } from "./api";
import { Icon } from "./Icon";
import { InvoicePanel } from "./InvoicePanel";
import { ExportMenu } from "./ExportMenu";
import { Pager } from "./Pager";
import { useLedger } from "./useLedger";
import { usePagedLedger } from "./usePagedLedger";
import { VirtualRows } from "./VirtualRows";

const ROW = 44;
const DAY = new Intl.DateTimeFormat(undefined, { day: "numeric", month: "short", year: "numeric", timeZone: "UTC" });
const KIND_ICON: Record<string, string> = { invoice: "invoice", receipt: "payments", payment: "payments", adjustment: "bolt" };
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

type Mode = "pages" | "scroll";

export function LedgerPage({ asOf, setAsOf, filters, setFilters, openCustomer, title, jumpToSeq }: Props) {
  const [summary, setSummary] = useState<LedgerSummary | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [selected, setSelected] = useState<number | null>(null);
  const [opened, setOpened] = useState<Txn | null>(null);
  const [jump, setJump] = useState<{ index: number; nonce: number } | null>(null);
  const [goto, setGoto] = useState("");
  // Pages (default) or one continuous scroll over every row; remembered.
  const [mode, setMode] = useState<Mode>(() => (localStorage.getItem("ledgerMode") as Mode) || "pages");
  const [page, setPage] = useState(1);
  const [size, setSize] = useState(() => Number(localStorage.getItem("ledgerPageSize")) || 100);
  const selectAfterLoad = useRef<number | null>(null);      // row to select once a page has loaded

  useEffect(() => {
    setSummary(null);
    api<LedgerSummary>("/v1/ledger/summary", { params: { as_of: asOf } }).then(setSummary, (e) => setError(String(e)));
  }, [asOf]);

  const visibleSeq = summary?.visible_seq ?? 0;
  const ledger = useLedger(mode === "scroll" ? visibleSeq : 0, filters);
  const paged = usePagedLedger(mode === "pages" ? visibleSeq : 0, filters, page, size);
  const filtered = Object.values(filters).some((v) => v);

  useEffect(() => { setSelected(null); setOpened(null); setPage(1); }, [filters, asOf, mode, size]);
  // A filtered view that ends before the requested page: settle on its last page.
  useEffect(() => { if (paged.pages !== null && page > paged.pages) setPage(paged.pages); }, [paged.pages, page]);

  // Go to a transaction number: in pages mode, its page, then its row.
  const goToSeq = useCallback((n: number) => {
    if (!n || n > visibleSeq) return;
    if (mode === "scroll") { setJump({ index: n - 1, nonce: Date.now() }); return; }
    const p = Math.ceil(n / size);
    selectAfterLoad.current = (n - 1) % size;
    if (p === page && !paged.loading) { setJump({ index: selectAfterLoad.current, nonce: Date.now() }); selectAfterLoad.current = null; }
    else setPage(p);
  }, [visibleSeq, mode, size, page, paged.loading]);
  useEffect(() => {
    if (mode === "pages" && !paged.loading && selectAfterLoad.current !== null && paged.rows.length) {
      setJump({ index: Math.min(selectAfterLoad.current, paged.rows.length - 1), nonce: Date.now() });
      selectAfterLoad.current = null;
    }
  }, [paged.loading, paged.rows, mode]);
  // Opened from the top-bar search with a transaction number.
  useEffect(() => { if (jumpToSeq && visibleSeq) goToSeq(jumpToSeq); }, [jumpToSeq, visibleSeq]); // eslint-disable-line react-hooks/exhaustive-deps

  const rowAt = useCallback((i: number) => (mode === "pages" ? paged.rows[i] : ledger.row(i)), [mode, paged.rows, ledger]);
  const open = useCallback((i: number) => { const t = rowAt(i); if (t) setOpened(t); }, [rowAt]);
  const goPage = useCallback((n: number) => setPage(Math.max(1, paged.pages !== null ? Math.min(n, paged.pages) : n)), [paged.pages]);

  // Escape closes the panel; / focuses filters; [ and ] flip pages.
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      const typing = e.target instanceof HTMLInputElement || e.target instanceof HTMLSelectElement;
      if (e.key === "Escape" && opened) {
        setOpened(null);
        (document.querySelector(".vviewport") as HTMLElement | null)?.focus();
      }
      if (e.key === "/" && !typing && !e.ctrlKey && !e.metaKey) {   // Ctrl+/ opens the assistant
        e.preventDefault();
        (document.getElementById("filter-kind") as HTMLElement | null)?.focus();
      }
      if (mode === "pages" && !typing && (e.key === "]" || e.key === "[")) {
        e.preventDefault();
        if (e.key === "]" && (paged.pages !== null ? page < paged.pages : paged.hasNext)) goPage(page + 1);
        if (e.key === "[" && page > 1) goPage(page - 1);
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [opened, mode, page, paged.pages, paged.hasNext, goPage]);

  const header = useMemo(() => (
    <>
      <span className="c-seq num">Seq</span><span className="c-date">Effective</span>
      <span className="c-rec">Recorded</span><span className="c-kind">Kind</span>
      <span className="c-ref">Reference</span><span className="c-entries">Debit → credit</span>
      <span className="c-amt num">Amount</span>
    </>
  ), []);

  const renderRow = useCallback((i: number) => {
    const t = rowAt(i);
    if (!t) {
      return mode === "scroll" && ledger.filtered && i >= ledger.total - 1 && !ledger.done
        ? <span className="loadingrow">Searching… scanned to seq {ledger.scannedTo.toLocaleString()} of {visibleSeq.toLocaleString()}</span>
        : <><span className="c-seq num muted">{mode === "scroll" && !ledger.filtered ? (i + 1).toLocaleString() : ""}</span><span className="skeleton" /></>;
    }
    const amount = t.entries.reduce((s, [, , a]) => (Number(a) > 0 ? s + Number(a) : s), 0);
    const debits = t.entries.filter(([, , a]) => Number(a) > 0);
    const credits = t.entries.filter(([, , a]) => Number(a) < 0);
    const acct = ([code, cust]: Entry) => (
      <span className={`acct a-${code}`} title={cust ? `${code} of customer ${cust}` : code}>
        {code}{cust && <small>·{cust.slice(0, 4)}</small>}
      </span>
    );
    return (
      <>
        <span className="c-seq num"><span className="seqno">{t.seq.toLocaleString()}</span></span>
        <span className="c-date">{DAY.format(new Date(t.effective_date))}</span>
        <span className="c-rec muted" title={when(t.recorded_at)}>{whenShort(t.recorded_at)}</span>
        <span className="c-kind"><span className={`badge kind k-${t.kind}`}><Icon name={KIND_ICON[t.kind] ?? "ledger"} size={12} /> {t.kind}</span></span>
        <span className="c-ref">{t.memo.number
          ? <span className="ref"><span className="muted">INV</span> {t.memo.number}</span>
          : <span className="muted">{t.ref_type === "bank_import" ? "Bank" : t.ref_type ?? ""} {shortId(t.ref_id)}</span>}</span>
        <span className="c-entries flow">
          {debits[0] && acct(debits[0])}
          <span className="arrow" aria-label="to">→</span>
          {credits[0] && acct(credits[0])}
          {t.entries.length > 2 && <span className="muted small">+{t.entries.length - 2}</span>}
        </span>
        <span className="c-amt num"><strong>{money(amount)}</strong></span>
      </>
    );
  }, [rowAt, mode, ledger, visibleSeq]);

  const noop = useCallback(() => undefined, []);
  const setFilter = (k: keyof Filters, v: string) => setFilters({ ...filters, [k]: v || undefined });
  const doGoto = (e: React.FormEvent) => {
    e.preventDefault();
    goToSeq(parseInt(goto.replace(/[,\s]/g, ""), 10));
  };

  if (error) return <div className="error">{error}</div>;
  const hidden = summary ? summary.head_seq - summary.visible_seq : 0;
  const total = mode === "pages" ? paged.rows.length : ledger.total;
  const from = paged.rows.length ? (page - 1) * size + 1 : 0;
  const to = from ? from + paged.rows.length - 1 : 0;

  return (
    <div className="ledger">
      <header className="pagehead row between">
        <div>
          <h1>{title}</h1>
          <p className="muted">Every ledger transaction, hash-chained and append-only.</p>
        </div>
        <div className="row">
        <ExportMenu dataset="ledger" params={{ ...filters, upto_seq: asOf ? visibleSeq : undefined }}
                    note={`${filtered ? "Matching" : "All"} transactions${asOf ? " known at the chosen time" : ""}` +
                          `${!filtered ? ` (${visibleSeq.toLocaleString()} rows)` : ""}, with the filters shown.`} />
        <div className="seg small" role="radiogroup" aria-label="How to browse">
          <button role="radio" aria-checked={mode === "pages"} className={mode === "pages" ? "on" : ""}
                  onClick={() => { setMode("pages"); localStorage.setItem("ledgerMode", "pages"); }}>Pages</button>
          <button role="radio" aria-checked={mode === "scroll"} className={mode === "scroll" ? "on" : ""}
                  onClick={() => { setMode("scroll"); localStorage.setItem("ledgerMode", "scroll"); }}>Continuous scroll</button>
        </div>
        </div>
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
        {filtered
          ? <button type="button" onClick={() => setFilters({})}>Clear filters</button>
          : <label>Go to seq <input value={goto} onChange={(e) => setGoto(e.target.value)} size={10} inputMode="numeric" />
              <button type="submit">Go</button></label>}
        {mode === "scroll" && (
          <span className="count">
            {ledger.filtered
              ? `${(ledger.total - (ledger.done ? 0 : 1)).toLocaleString()}${ledger.done ? "" : "+"} matches`
              : `${visibleSeq.toLocaleString()} transactions`}
          </span>
        )}
      </form>
      {(mode === "pages" ? paged.error : ledger.error) && <div className="error">{mode === "pages" ? paged.error : ledger.error}</div>}
      <div className={"split" + (opened ? " with-panel" : "")}>
        <div className="gridcol">
          {summary
            ? <VirtualRows total={total} rowHeight={ROW} selected={selected} onSelect={setSelected} onOpen={open}
                           onRange={mode === "pages" ? noop : ledger.onRange} renderRow={renderRow} header={header} jumpTo={jump}
                           label="Ledger transactions. Arrow keys move, Enter opens, Escape closes." />
            : <div className="muted pad">Loading ledger…</div>}
          {mode === "pages" && summary && (
            <Pager page={page} pages={paged.pages} hasNext={paged.hasNext} onPage={goPage} from={from} to={to}
                   total={paged.total} pageSize={size} sizes={[50, 100, 200, 500]} label="Ledger pages"
                   busy={paged.loading && filtered ? true : paged.loading}
                   onPageSize={(n) => { setSize(n); localStorage.setItem("ledgerPageSize", String(n)); }} />
          )}
          {mode === "pages" && paged.loading && filtered && paged.scannedTo > 0 && (
            <p className="muted small">Searching… scanned to seq {paged.scannedTo.toLocaleString()} of {visibleSeq.toLocaleString()}</p>
          )}
        </div>
        {opened && <TxnPanel txn={opened} onClose={() => setOpened(null)} openCustomer={openCustomer}
                             filterCustomer={(c) => setFilters({ customer_id: c })} />}
      </div>
      <p className="hint">{mode === "pages"
        ? "↑ ↓ to move · Enter to open · Esc to close · [ ] to change page · / for filters"
        : "↑ ↓ PgUp PgDn Home End to move · Enter to open · Esc to close · / for filters · drag the scrollbar to jump"}</p>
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
