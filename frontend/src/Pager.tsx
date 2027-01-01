// Page controls shared by lists. When the total is unknown (a filtered ledger
// view, where counting every match would mean scanning millions of rows),
// `pages` is null: there is no "last page", and Next is enabled by hasNext.
import { useEffect, useState } from "react";

interface Props {
  page: number;
  pages: number | null;
  hasNext?: boolean;
  onPage: (n: number) => void;
  from: number;               // first row shown (1-based), 0 when empty
  to: number;
  total: number | null;       // null when unknown
  pageSize: number;
  sizes: number[];
  onPageSize: (n: number) => void;
  label: string;
  busy?: boolean;
}

export function Pager({ page, pages, hasNext, onPage, from, to, total, pageSize, sizes, onPageSize, label, busy }: Props) {
  const [input, setInput] = useState(String(page));
  useEffect(() => setInput(String(page)), [page]);
  const canNext = pages !== null ? page < pages : !!hasNext;
  const jump = (e: React.FormEvent) => {
    e.preventDefault();
    const n = parseInt(input, 10);
    if (n >= 1) onPage(pages !== null ? Math.min(n, pages) : n);
  };
  return (
    <nav className="pagerbar" aria-label={label}>
      <span className="muted small">
        {total !== null
          ? <>{from.toLocaleString()}–{to.toLocaleString()} of {total.toLocaleString()}</>
          : <>rows {from.toLocaleString()}–{to.toLocaleString()}{canNext ? ", more after" : ", end"}</>}
        {busy && " · loading…"}
      </span>
      <div className="pager-nav">
        <button className="iconbtn sm" onClick={() => onPage(1)} disabled={page <= 1} aria-label="First page">«</button>
        <button className="iconbtn sm" onClick={() => onPage(page - 1)} disabled={page <= 1} aria-label="Previous page">‹</button>
        {pages !== null ? (
          <form onSubmit={jump} className="pager-jump">
            <input value={input} onChange={(e) => setInput(e.target.value.replace(/\D/g, ""))} onBlur={() => setInput(String(page))}
                   aria-label="Page number" inputMode="numeric" />
            <span className="muted">/ {pages.toLocaleString()}</span>
          </form>
        ) : <span className="muted pager-jump">page {page.toLocaleString()}</span>}
        <button className="iconbtn sm" onClick={() => onPage(page + 1)} disabled={!canNext} aria-label="Next page">›</button>
        {pages !== null && (
          <button className="iconbtn sm" onClick={() => onPage(pages)} disabled={page >= pages} aria-label="Last page">»</button>
        )}
      </div>
      <select value={pageSize} onChange={(e) => onPageSize(Number(e.target.value))} aria-label="Rows per page">
        {sizes.map((n) => <option key={n} value={n}>{n} per page</option>)}
      </select>
    </nav>
  );
}
