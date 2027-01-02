// Invoices, newest first, page by page. Exact totals and instant jumps to any
// page or invoice number, because numbers are gapless per financial year
// (GET /v1/invoices maps a page straight to a number range).
// Keyboard: Up/Down select, Enter opens, Escape closes, [ and ] flip pages.
import { useCallback, useEffect, useRef, useState } from "react";
import { api, money } from "./api";
import { Avatar } from "./Avatar";
import { ExportMenu } from "./ExportMenu";
import { InvoicePanel } from "./InvoicePanel";
import { Pager } from "./Pager";

interface Row {
  id: string; fy: number; number: number; kind: string; customer_id: string; customer_ref: string;
  customer_name: string | null; period_month: string | null; currency: string; total: string; issued_at: string;
  source: string; lines: number;
}
interface PageData { invoices: Row[]; total: number; page: number; pages: number; page_size: number; years: { fy: number; count: number }[] }

const MONTH = new Intl.DateTimeFormat(undefined, { month: "short", year: "numeric", timeZone: "UTC" });
const DATE = new Intl.DateTimeFormat(undefined, { day: "numeric", month: "short", year: "numeric" });
const TIME = new Intl.DateTimeFormat(undefined, { hour: "2-digit", minute: "2-digit", hour12: false });

export function InvoicesPage({ openCustomer }: { openCustomer: (id: string) => void }) {
  const [page, setPage] = useState(1);
  const [size, setSize] = useState(() => Number(localStorage.getItem("invoicesPageSize")) || 50);
  const [data, setData] = useState<PageData | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [sel, setSel] = useState(0);
  const [open, setOpen] = useState<string | null>(null);
  const [goto, setGoto] = useState("");
  const [gotoMsg, setGotoMsg] = useState<string | null>(null);
  const want = useRef<{ fy: number; number: number } | null>(null);   // select this invoice after loading
  const table = useRef<HTMLDivElement>(null);

  useEffect(() => {
    let live = true;
    setLoading(true);
    api<PageData>("/v1/invoices", { params: { page, page_size: size } }).then((d) => {
      if (!live) return;
      setData(d);
      setError(null);
      const w = want.current;
      want.current = null;
      const i = w ? d.invoices.findIndex((r) => r.fy === w.fy && r.number === w.number) : 0;
      setSel(Math.max(0, i));
      if (w && i >= 0) setOpen(d.invoices[i].id);
    }, (e) => live && setError(String(e))).finally(() => live && setLoading(false));
    return () => { live = false; };
  }, [page, size]);

  const goPage = useCallback((n: number) => setPage(Math.max(1, data ? Math.min(n, data.pages) : n)), [data]);

  // Keep the selected row visible.
  useEffect(() => {
    table.current?.querySelector(`[data-row="${sel}"]`)?.scrollIntoView({ block: "nearest" });
  }, [sel, data]);

  const onKey = (e: React.KeyboardEvent) => {
    const rows = data?.invoices ?? [];
    if (e.target instanceof HTMLInputElement) return;
    const keys: Record<string, () => void> = {
      ArrowDown: () => setSel((s) => Math.min(rows.length - 1, s + 1)),
      ArrowUp: () => setSel((s) => Math.max(0, s - 1)),
      Enter: () => rows[sel] && setOpen(rows[sel].id),
      Escape: () => setOpen(null),
      "]": () => goPage(page + 1),
      "[": () => goPage(page - 1),
    };
    if (keys[e.key]) { e.preventDefault(); keys[e.key](); }
  };

  const doGoto = (e: React.FormEvent) => {
    e.preventDefault();
    setGotoMsg(null);
    const m = goto.trim().match(/^(\d{4})\s*[-/ ]\s*0*(\d+)$/);
    if (!m || !data) { setGotoMsg("Type an invoice number like 2026-000123."); return; }
    const fy = Number(m[1]), n = Number(m[2]);
    let offset = 0;
    for (const y of data.years) {
      if (y.fy === fy) {
        if (n < 1 || n > y.count) { setGotoMsg(`FY ${fy} has invoices 1 to ${y.count.toLocaleString()}.`); return; }
        const index = offset + (y.count - n);
        want.current = { fy, number: n };
        const p = Math.floor(index / size) + 1;
        if (p === page) {                                   // already on that page
          const i = data.invoices.findIndex((r) => r.fy === fy && r.number === n);
          setSel(i); setOpen(data.invoices[i].id); want.current = null;
        } else setPage(p);
        return;
      }
      offset += y.count;
    }
    setGotoMsg(`No invoices in FY ${fy}.`);
  };

  const rows = data?.invoices ?? [];
  const from = data && data.total ? (data.page - 1) * data.page_size + 1 : 0;
  const to = data ? from + rows.length - 1 : 0;

  return (
    <div className="invoices" onKeyDown={onKey}>
      <header className="pagehead row between">
        <div>
          <h1>Invoices</h1>
          <p className="muted">Newest first. Numbers run 1, 2, 3… with no gaps in each financial year.</p>
        </div>
        <div className="row">
          {data?.years.map((y) => <span key={y.fy} className="badge">FY {y.fy}: {y.count.toLocaleString()}</span>)}
          <ExportMenu dataset="invoices" note={data ? `All ${data.total.toLocaleString()} invoices, newest first.` : undefined} />
        </div>
      </header>
      <form className="toolbar" onSubmit={doGoto}>
        <label>Go to invoice <input value={goto} onChange={(e) => setGoto(e.target.value)} placeholder="2026-000123" size={12} /></label>
        <button type="submit">Go</button>
        {gotoMsg && <span className="error">{gotoMsg}</span>}
        <span className="count muted small">↑ ↓ select · Enter open · Esc close · [ ] pages</span>
      </form>
      {error && <div className="error">{error}</div>}
      <div className={"split" + (open ? " with-panel" : "")}>
        <section className="card tablecard">
          {rows.length > 0 && (
            <div className="tablesum">
              <span><strong>{rows.length}</strong> invoices on this page</span>
              <span>Page total <strong className="num">{money(rows.reduce((a, r) => a + Number(r.total), 0))}</strong>{" "}
                <span className="muted">{rows[0].currency}</span></span>
              <span className="muted">{rows.filter((r) => r.source === "period close").length} from period closes</span>
            </div>
          )}
          <div className="scroll-area" ref={table} tabIndex={0} aria-label="Invoices">
            <table className="lines invtable">
              <thead>
                <tr><th>Invoice</th><th>Customer</th><th>Period</th><th className="num">Lines</th>
                  <th className="num">Total</th><th>Issued</th><th>Source</th></tr>
              </thead>
              <tbody>
                {rows.map((r, i) => (
                  <tr key={r.id} data-row={i} className={(i === sel ? "sel " : "") + (r.id === open ? "open" : "")}
                      onClick={() => { setSel(i); setOpen(r.id); }} aria-selected={i === sel}>
                    <td>
                      <span className="invno"><span className="fy">{r.fy}-</span>{String(r.number).padStart(6, "0")}</span>
                      {r.kind !== "invoice" && <span className="badge">{r.kind}</span>}
                    </td>
                    <td>
                      <span className="who">
                        <Avatar name={r.customer_name} fallback={r.customer_ref} />
                        <span className="who-text">
                          <button className="link" onClick={(e) => { e.stopPropagation(); openCustomer(r.customer_id); }}>
                            {r.customer_name ?? r.customer_ref}</button>
                          {r.customer_name && <span className="muted small">{r.customer_ref}</span>}
                        </span>
                      </span>
                    </td>
                    <td>{r.period_month ? <span className="chip">{MONTH.format(new Date(r.period_month))}</span> : <span className="muted">—</span>}</td>
                    <td className="num muted">{r.lines}</td>
                    <td className="num"><span className="amount">{money(r.total)}</span> <span className="muted small">{r.currency}</span></td>
                    <td><span className="stack"><span>{DATE.format(new Date(r.issued_at))}</span>
                      <span className="muted small">{TIME.format(new Date(r.issued_at))}</span></span></td>
                    <td><span className={`src src-${r.source.replace(/\s/g, "-")}`}><i />{r.source}</span></td>
                  </tr>
                ))}
                {!loading && rows.length === 0 && <tr><td colSpan={7} className="muted">No invoices yet.</td></tr>}
              </tbody>
            </table>
          </div>
          {data && (
            <Pager page={data.page} pages={data.pages} onPage={goPage} from={from} to={to} total={data.total}
                   pageSize={size} sizes={[25, 50, 100, 200]} busy={loading} label="Invoice pages"
                   onPageSize={(n) => { setSize(n); setPage(1); localStorage.setItem("invoicesPageSize", String(n)); }} />
          )}
        </section>
        {open && (
          <aside className="panel" aria-label="Invoice detail">
            <header><h2>Invoice</h2><button onClick={() => setOpen(null)} aria-label="Close panel">✕</button></header>
            <InvoicePanel id={open} onCustomer={openCustomer} />
          </aside>
        )}
      </div>
    </div>
  );
}
