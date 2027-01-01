// Customers: a searchable list and a profile built from the ledger.
//
// The profile's figures (billed, paid, receivable, the receivable over time,
// recent activity) come from the customer's own ledger transactions: a
// customer has a few hundred at most, found through their AR account.
//
// Notes are the record two people can edit at once. Nobody loses work
// without being told:
//  - the draft is saved to localStorage on every keystroke, so a refresh,
//    crash or closed tab keeps it (and says it was restored);
//  - while editing, the note is re-read every 10 s; if someone else saved, a
//    banner says so before you press Save;
//  - Save sends If-Match: <version you started from>. If the note moved on,
//    the server answers 409 with the current text, and you choose: take
//    theirs, keep yours (knowingly replacing theirs), or merge the two.
import { useEffect, useMemo, useRef, useState } from "react";
import { api, ApiError, money, shortId, when, whenShort, type Note, type Txn, type TxnPage } from "./api";
import { AreaChart } from "./Charts";
import { Icon } from "./Icon";
import { InvoicePanel } from "./InvoicePanel";

interface Customer { id: string; external_ref: string; erased: boolean; name: string | null; email: string | null }
interface CustomerDetail {
  id: string;
  external_ref: string;
  erased_at: string | null;
  created_at: string;
  personal_data: { name?: string | null; email?: string | null } | null;
}

export function CustomersPage({ id, initialQuery, openCustomer, showInLedger }: {
  id: string | null; initialQuery: string; openCustomer: (id: string) => void; showInLedger: (id: string) => void;
}) {
  const [q, setQ] = useState(initialQuery);
  // A search from the top bar sets the query; opening a customer (no query in
  // the address) keeps the one you typed.
  useEffect(() => { if (initialQuery) setQ(initialQuery); }, [initialQuery]);
  const [list, setList] = useState<Customer[]>([]);
  const [total, setTotal] = useState<number | null>(null);
  const [matches, setMatches] = useState(0);
  const [loading, setLoading] = useState(false);
  const [reload, setReload] = useState(0);
  const [page, setPage] = useState(1);
  const [pages, setPages] = useState(1);
  const [pageSize, setPageSize] = useState(() => Number(localStorage.getItem("customersPageSize")) || 25);
  const [pageInput, setPageInput] = useState("1");
  // Typing waits 200 ms before searching; changing page fetches at once.
  const [dq, setDq] = useState(q);
  useEffect(() => { const t = setTimeout(() => setDq(q), 200); return () => clearTimeout(t); }, [q]);
  // After crossing a page with the arrow keys, select the first or last row of the new page.
  const selectAfterLoad = useRef<"first" | "last" | null>(null);

  useEffect(() => {
    let live = true;
    setLoading(true);
    api<{ customers: Customer[]; total: number; matches: number; page: number; pages: number }>(
      "/v1/customers", { params: { q: dq, page, page_size: pageSize } })
      .then((r) => {
        if (!live) return;
        setList(r.customers); setTotal(r.total); setMatches(r.matches); setPages(r.pages);
        if (r.page !== page) setPage(r.page);          // the server clamps a page past the end
        setPageInput(String(r.page));
        const pick = selectAfterLoad.current;
        selectAfterLoad.current = null;
        if (pick && r.customers.length) openCustomer(r.customers[pick === "first" ? 0 : r.customers.length - 1].id);
      }, () => undefined)
      .finally(() => live && setLoading(false));
    return () => { live = false; };
  }, [dq, page, pageSize, reload]); // eslint-disable-line react-hooks/exhaustive-deps

  const goPage = (n: number) => setPage(Math.min(Math.max(1, n), pages));

  // Up/Down walk the list, crossing into the next or previous page;
  // PageUp/PageDown flip pages.
  const onKey = (e: React.KeyboardEvent) => {
    if (e.key === "PageDown" || e.key === "PageUp") {
      e.preventDefault();
      goPage(page + (e.key === "PageDown" ? 1 : -1));
      return;
    }
    if (!list.length || (e.key !== "ArrowDown" && e.key !== "ArrowUp")) return;
    e.preventDefault();
    const i = list.findIndex((c) => c.id === id);
    if (e.key === "ArrowDown" && i === list.length - 1 && page < pages) {
      selectAfterLoad.current = "first";
      goPage(page + 1);
      return;
    }
    if (e.key === "ArrowUp" && i === 0 && page > 1) {
      selectAfterLoad.current = "last";
      goPage(page - 1);
      return;
    }
    const next = e.key === "ArrowDown" ? Math.min(list.length - 1, i + 1) : Math.max(0, i - 1);
    openCustomer(list[next].id);
  };

  const first = matches ? (page - 1) * pageSize + 1 : 0;
  const last = Math.min(matches, page * pageSize);

  return (
    <>
      <header className="pagehead row between">
        <div>
          <h1>Customers</h1>
          <p className="muted">{total !== null ? `${total.toLocaleString()} customers · ` : ""}personal data encrypted per
            customer · notes safe to edit together</p>
        </div>
      </header>
      <div className="customers">
        <aside className="card clist" aria-label="Customer list">
          <div className="search inset">
            <Icon name="search" size={16} />
            <input value={q} onChange={(e) => { setQ(e.target.value); setPage(1); }} onKeyDown={onKey}
                   placeholder="Reference (cust-0012…) or customer id" aria-label="Find a customer" />
          </div>
          <p className="muted small hint-line">{loading ? "Loading…" : q ? `${matches.toLocaleString()} matching “${q}”` :
            "Names are encrypted, so search by reference. ↑ ↓ to move, PgUp/PgDn for pages."}</p>
          <ul role="listbox" aria-label="Customers">
            {list.map((c) => (
              <li key={c.id}>
                <button role="option" aria-selected={c.id === id} className={"crow" + (c.id === id ? " on" : "")}
                        onClick={() => openCustomer(c.id)}>
                  <Avatar name={c.name} fallback={c.external_ref} erased={c.erased} />
                  <span className="cwho">
                    <strong>{c.erased ? "Erased customer" : c.name ?? c.external_ref}</strong>
                    <span className="muted small">{c.external_ref}{c.email ? ` · ${c.email}` : ""}</span>
                  </span>
                  {c.erased && <span className="badge">erased</span>}
                </button>
              </li>
            ))}
            {!loading && list.length === 0 && <li className="muted pad">No customer starts with “{q}”.</li>}
          </ul>
          {matches > 0 && (
            <nav className="pager" aria-label="Customer pages">
              <div className="pager-nav">
                <button className="iconbtn sm" onClick={() => goPage(1)} disabled={page <= 1} aria-label="First page">«</button>
                <button className="iconbtn sm" onClick={() => goPage(page - 1)} disabled={page <= 1} aria-label="Previous page">‹</button>
                <form onSubmit={(e) => { e.preventDefault(); goPage(parseInt(pageInput, 10) || 1); }} className="pager-jump">
                  <input value={pageInput} onChange={(e) => setPageInput(e.target.value.replace(/\D/g, ""))}
                         onBlur={() => setPageInput(String(page))} aria-label="Page number" inputMode="numeric" />
                  <span className="muted">/ {pages.toLocaleString()}</span>
                </form>
                <button className="iconbtn sm" onClick={() => goPage(page + 1)} disabled={page >= pages} aria-label="Next page">›</button>
                <button className="iconbtn sm" onClick={() => goPage(pages)} disabled={page >= pages} aria-label="Last page">»</button>
              </div>
              <div className="pager-meta muted small">
                <span>{first.toLocaleString()}–{last.toLocaleString()} of {matches.toLocaleString()}</span>
                <label>
                  <select value={pageSize} aria-label="Customers per page" onChange={(e) => {
                    const n = Number(e.target.value);
                    setPageSize(n); setPage(1); localStorage.setItem("customersPageSize", String(n));
                  }}>
                    {[25, 50, 100].map((n) => <option key={n} value={n}>{n} per page</option>)}
                  </select>
                </label>
              </div>
            </nav>
          )}
        </aside>
        {id ? <CustomerProfile key={id} id={id} showInLedger={showInLedger} onErased={() => setReload((n) => n + 1)} />
            : (
              <section className="card empty-state">
                <span className="kicon big"><Icon name="customers" size={26} /></span>
                <h2>Pick a customer</h2>
                <p className="muted">Choose one from the list, search by reference, or open one from an invoice.</p>
              </section>
            )}
      </div>
    </>
  );
}

function Avatar({ name, fallback, erased, size = "" }: { name?: string | null; fallback: string; erased?: boolean; size?: string }) {
  // Initials from the alphabetic words of the name ("Ada Lovelace" -> AL); with
  // only one such word, add the reference's last character so look-alike names
  // ("Customer 000123") still differ.
  const words = erased ? [] : (name ?? fallback).split(/[\s-]+/).filter((w) => /^[a-z]/i.test(w));
  const initials = erased ? "?" : words.length >= 2 ? words[0][0] + words[words.length - 1][0]
    : (words[0]?.[0] ?? "") + fallback.slice(-1);
  // A stable, well-spread hue per customer (FNV-1a hash of the reference).
  let h = 2166136261;
  for (const ch of fallback) h = Math.imul(h ^ ch.charCodeAt(0), 16777619) >>> 0;
  h ^= h >>> 13;                                   // final mix: look-alike references get far-apart hues
  h = Math.imul(h, 0x5bd1e995) >>> 0;
  h = (h ^ (h >>> 15)) % 360;
  return (
    <span className={`avatar ${size}`} aria-hidden="true"
          style={erased ? undefined : { background: `linear-gradient(135deg, hsl(${h} 70% 58%), hsl(${(h + 40) % 360} 70% 48%))`, color: "#fff" }}>
      {initials.toUpperCase() || "?"}
    </span>
  );
}

interface Activity { txns: Txn[]; billed: number; paid: number; balance: number; invoices: number; last: string | null;
                     months: string[]; trend: number[] }

function summarise(customerId: string, txns: Txn[]): Activity {
  let billed = 0, paid = 0;
  const byMonth = new Map<string, number>();
  for (const t of txns) {
    for (const [code, cust, amt] of t.entries) {
      if (code !== "AR" || cust !== customerId) continue;
      const a = Number(amt);
      if (a > 0) billed += a; else paid -= a;
      const m = t.effective_date.slice(0, 7);
      byMonth.set(m, (byMonth.get(m) ?? 0) + a);
    }
  }
  // Receivable at the end of each of the last 12 months (running balance).
  const now = new Date();
  const months: string[] = [];
  for (let i = 11; i >= 0; i--) {
    const d = new Date(Date.UTC(now.getUTCFullYear(), now.getUTCMonth() - i, 1));
    months.push(d.toISOString().slice(0, 10));
  }
  const sorted = [...byMonth.entries()].sort();
  const trend = months.map((m) => sorted.filter(([k]) => k <= m.slice(0, 7)).reduce((s, [, v]) => s + v, 0));
  return {
    txns: [...txns].reverse(), billed, paid, balance: billed - paid,
    invoices: txns.filter((t) => t.kind === "invoice").length,
    last: txns.length ? txns[txns.length - 1].recorded_at : null, months, trend,
  };
}

function CustomerProfile({ id, showInLedger, onErased }: { id: string; showInLedger: (id: string) => void; onErased: () => void }) {
  const [c, setC] = useState<CustomerDetail | null>(null);
  const [txns, setTxns] = useState<Txn[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [openInvoice, setOpenInvoice] = useState<string | null>(null);
  const [confirmErase, setConfirmErase] = useState(false);
  const [copied, setCopied] = useState(false);

  useEffect(() => {
    api<CustomerDetail>(`/v1/customers/${id}`).then(setC, (e) => setError(String(e)));
    (async () => {
      const all: Txn[] = [];
      let from: number | null = 1;
      while (from !== null && all.length < 2000) {
        const page: TxnPage = await api<TxnPage>("/v1/ledger/transactions", { params: { customer_id: id, from_seq: from, limit: 500 } });
        all.push(...page.rows);
        from = page.next_seq;
      }
      setTxns(all);
    })().catch((e) => setError(String(e)));
  }, [id]);

  const a = useMemo(() => (txns ? summarise(id, txns) : null), [id, txns]);
  if (error) return <div className="error">{error}</div>;
  if (!c) return <section className="card"><p className="muted">Loading customer…</p></section>;
  const erased = !!c.erased_at;
  const name = erased ? "Erased customer" : c.personal_data?.name ?? c.external_ref;

  const erase = async () => {
    await api(`/v1/customers/${id}/personal-data`, { method: "DELETE" });
    setConfirmErase(false);
    setC(await api<CustomerDetail>(`/v1/customers/${id}`));
    onErased();
  };

  return (
    <div className="profile">
      <section className="card hero">
        <Avatar name={c.personal_data?.name} fallback={c.external_ref} erased={erased} size="xl" />
        <div className="hero-main">
          <div className="row">
            <h2 className="hero-name">{name}</h2>
            <span className={`badge ${erased ? "" : "s-done"}`}>{erased ? "personal data erased" : "active"}</span>
          </div>
          <div className="hero-meta muted">
            {!erased && c.personal_data?.email && <span><Icon name="invoice" size={14} /> {c.personal_data.email}</span>}
            <span>{c.external_ref}</span>
            <button className="link small" onClick={() => { void navigator.clipboard?.writeText(c.id); setCopied(true); setTimeout(() => setCopied(false), 1500); }}
                    title={c.id}>{copied ? "id copied" : `id ${shortId(c.id)}`}</button>
            <span>customer since {new Date(c.created_at).toLocaleDateString(undefined, { month: "short", year: "numeric" })}</span>
            {a?.last && <span>last activity {whenShort(a.last)}</span>}
          </div>
        </div>
        <div className="hero-actions">
          <button className="primary" onClick={() => showInLedger(c.id)}><Icon name="ledger" size={16} /> Open in ledger</button>
          {!erased && <button className="danger-ghost" onClick={() => setConfirmErase(true)}><Icon name="lock" size={16} /> Erase personal data</button>}
        </div>
      </section>

      {confirmErase && (
        <section className="card danger-zone" role="alertdialog" aria-label="Confirm erasure">
          <h2><Icon name="lock" size={16} /> Erase {name}'s personal data?</h2>
          <p>Their name and email are deleted for good: the encryption key is destroyed, so no copy in this system can be read
            again. Invoices and ledger entries stay, because they only refer to the anonymous customer id. This cannot be undone.</p>
          <div className="row">
            <button className="danger" onClick={erase}>Erase permanently</button>
            <button onClick={() => setConfirmErase(false)}>Cancel</button>
          </div>
        </section>
      )}

      <section className="kpis" aria-label="Customer figures">
        <Stat tone="amber" icon="clock" label="Receivable now" value={a ? money(a.balance) : "…"}
              note={a && a.billed ? `${((a.paid / a.billed) * 100).toFixed(1)}% of billed is paid` : ""} />
        <Stat tone="violet" icon="invoice" label="Total billed" value={a ? money(a.billed) : "…"} note="all time" />
        <Stat tone="teal" icon="payments" label="Total paid" value={a ? money(a.paid) : "…"} note="receipts and payments" />
        <Stat tone="blue" icon="ledger" label="Invoices" value={a ? a.invoices.toLocaleString() : "…"}
              note={a ? `${a.txns.length} ledger transactions` : ""} />
      </section>

      <div className="profile-grid">
        <section className="card">
          <h2>Receivable over time</h2>
          {a ? <AreaChart months={a.months} values={a.trend} currency="" /> : <p className="muted">Loading…</p>}
          <p className="muted small">What this customer owed at the end of each month, from their ledger entries.</p>
        </section>
        <section className="card">
          <header className="row between"><h2>Recent activity</h2>
            <button className="link small" onClick={() => showInLedger(c.id)}>All in ledger <Icon name="arrow" size={14} /></button></header>
          <ul className="activity">
            {a?.txns.slice(0, 8).map((t) => {
              const ar = t.entries.find(([code, cust]) => code === "AR" && cust === id);
              const amt = ar ? Number(ar[2]) : 0;
              const invoiceId = t.ref_type === "invoice" ? t.ref_id : t.memo.invoice_id ?? null;
              return (
                <li key={t.seq}>
                  <span className={`dot k-${t.kind}`}><Icon name={t.kind === "invoice" ? "invoice" : "payments"} size={16} /></span>
                  <span className="what">
                    <strong>{t.kind === "invoice" ? `Invoice ${t.memo.number ?? ""}` : t.kind === "receipt" ? "Payment received" : t.kind}</strong>
                    <span className="muted small">{t.effective_date} · seq {t.seq.toLocaleString()}</span>
                  </span>
                  <span className={"num " + (amt < 0 ? "pos" : "")}>{amt < 0 ? "−" : ""}{money(Math.abs(amt))}</span>
                  {invoiceId && <button className="link small" onClick={() => setOpenInvoice(openInvoice === invoiceId ? null : invoiceId)}>
                    {openInvoice === invoiceId ? "hide" : "details"}</button>}
                </li>
              );
            })}
            {a && a.txns.length === 0 && <li className="muted">No ledger activity yet.</li>}
          </ul>
        </section>
      </div>

      {openInvoice && (
        <section className="card"><InvoicePanel id={openInvoice} onCustomer={() => undefined} /></section>
      )}

      <NotesEditor customerId={c.id} />
    </div>
  );
}

function Stat({ tone, icon, label, value, note }: { tone: string; icon: string; label: string; value: string; note: string }) {
  return (
    <article className={`kpi t-${tone}`}>
      <span className="kicon"><Icon name={icon} /></span>
      <div className="klabel">{label}</div>
      <div className="kvalue num">{value}</div>
      <div className="knote"><span className="muted">{note}</span></div>
    </article>
  );
}

function NotesEditor({ customerId }: { customerId: string }) {
  const draftKey = `note-draft:${customerId}`;
  const [who, setWho] = useState(() => localStorage.getItem("displayName") ?? "");
  const [base, setBase] = useState<Note | null>(null);          // the version this edit started from
  const [text, setText] = useState("");
  const [restored, setRestored] = useState(false);
  const [remote, setRemote] = useState<Note | null>(null);      // someone saved since we started
  const [conflict, setConflict] = useState<Note | null>(null);  // the save was refused: their version
  const [merged, setMerged] = useState("");
  const [status, setStatus] = useState<string | null>(null);
  const dirty = base !== null && text !== base.body;
  const baseRef = useRef<Note | null>(null);
  baseRef.current = base;

  useEffect(() => {
    api<Note>(`/v1/customers/${customerId}/notes`).then((n) => {
      setBase(n);
      const saved = localStorage.getItem(draftKey);
      if (saved !== null) {
        const d = JSON.parse(saved) as { text: string; baseVersion: number };
        setText(d.text);
        setRestored(true);
        if (d.baseVersion !== n.version) setBase({ ...n, version: d.baseVersion, body: n.body }); // keep the true starting point
      } else {
        setText(n.body);
      }
    });
  }, [customerId]); // eslint-disable-line react-hooks/exhaustive-deps

  // Keep the draft safe on every change.
  useEffect(() => {
    if (!base) return;
    if (dirty) localStorage.setItem(draftKey, JSON.stringify({ text, baseVersion: base.version }));
    else localStorage.removeItem(draftKey);
  }, [text, base, dirty, draftKey]);

  // Notice other people's saves while we type.
  useEffect(() => {
    const t = setInterval(async () => {
      const b = baseRef.current;
      if (!b) return;
      try {
        const n = await api<Note>(`/v1/customers/${customerId}/notes`);
        setRemote(n.version !== b.version ? n : null);
      } catch { /* offline: the save will tell */ }
    }, 10000);
    return () => clearInterval(t);
  }, [customerId]);

  const save = async (body: string, ifMatch: number) => {
    if (!who.trim()) { setStatus("Enter your name first, so others can see who changed the note."); return; }
    localStorage.setItem("displayName", who.trim());
    setStatus("Saving…");
    try {
      const n = await api<Note>(`/v1/customers/${customerId}/notes`, {
        method: "PUT", body: JSON.stringify({ body, updated_by: who.trim() }), headers: { "If-Match": String(ifMatch) },
      });
      setBase(n);
      setText(n.body);
      setConflict(null);
      setRemote(null);
      setRestored(false);
      localStorage.removeItem(draftKey);
      setStatus(`Saved as version ${n.version}.`);
    } catch (e) {
      if (e instanceof ApiError && e.status === 409) {
        setConflict(e.body.current as Note);
        setMerged(`${(e.body.current as Note).body}\n${body}`);
        setStatus(null);
      } else {
        setStatus(`Not saved: ${e instanceof Error ? e.message : e}. Your text is kept in this browser.`);
      }
    }
  };

  if (!base) return <section className="card"><p className="muted">Loading notes…</p></section>;
  return (
    <section className="card notes" aria-label="Customer notes">
      <header className="row between">
        <h2><Icon name="ledger" size={16} /> Notes</h2>
        <span className="badge">
          v{base.version}{base.updated_by ? ` · ${base.updated_by}, ${whenShort(base.updated_at)}` : " · no notes yet"}
        </span>
      </header>
      <div className="row notes-who">
        <label className="muted">Editing as <input value={who} onChange={(e) => setWho(e.target.value)} size={16}
                                                    placeholder="your name" /></label>
        {dirty && <span className="pill p-connecting">unsaved changes · kept in this browser</span>}
      </div>
      {restored && <p className="info">Restored your unsaved draft from this browser.</p>}
      {remote && !conflict && (
        <p className="warn">{remote.updated_by} saved version {remote.version} at {when(remote.updated_at)} while you were
          editing. {dirty ? "When you save, you will see both versions and choose." : ""}
          {!dirty && <button className="link" onClick={() => { setBase(remote); setText(remote.body); setRemote(null); }}>Load it</button>}
        </p>
      )}
      {!conflict && (
        <>
          <textarea value={text} onChange={(e) => setText(e.target.value)} rows={6} aria-label="Note text"
                    placeholder="Payment terms, contacts, anything the team should know…" />
          <div className="row">
            <button className="primary" onClick={() => save(text, base.version)} disabled={!dirty}>Save note</button>
            {dirty && <button className="link" onClick={() => setText(base.body)}>Discard my changes</button>}
            {status && <span className="muted">{status}</span>}
          </div>
        </>
      )}
      {conflict && (
        <div className="conflict" role="alertdialog" aria-label="Edit conflict">
          <p className="warn">
            <strong>{conflict.updated_by}</strong> saved a different version ({conflict.version}) at {when(conflict.updated_at)}.
            You started from version {base.version}. Nothing has been overwritten. Choose what to keep:
          </p>
          <div className="three">
            <div><h4>Theirs (saved)</h4><pre>{conflict.body || "(empty)"}</pre>
              <button onClick={() => { setBase(conflict); setText(conflict.body); setConflict(null); localStorage.removeItem(draftKey); }}>
                Use theirs, drop mine</button></div>
            <div><h4>Yours (not saved)</h4><pre>{text || "(empty)"}</pre>
              <button onClick={() => save(text, conflict.version)}>Keep mine, replace theirs</button></div>
            <div><h4>Merge</h4><textarea value={merged} onChange={(e) => setMerged(e.target.value)} rows={8} aria-label="Merged note" />
              <button className="primary" onClick={() => save(merged, conflict.version)}>Save merged</button></div>
          </div>
        </div>
      )}
    </section>
  );
}
