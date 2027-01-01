// Customers and their notes: the record two people can edit at once.
//
// Nobody loses work without being told:
//  - the draft is saved to localStorage on every keystroke, so a refresh,
//    crash or closed tab keeps it (and says it was restored);
//  - while editing, the note is re-read every 10 s; if someone else saved, a
//    banner says so before you press Save;
//  - Save sends If-Match: <version you started from>. If the note moved on,
//    the server answers 409 with the current text, and you choose: take
//    theirs, keep yours (knowingly replacing theirs), or merge the two.
import { useEffect, useRef, useState } from "react";
import { api, ApiError, money, shortId, when, type Note } from "./api";

interface Customer { id: string; external_ref: string; erased: boolean }
interface CustomerDetail {
  id: string;
  external_ref: string;
  erased_at: string | null;
  created_at: string;
  personal_data: { name?: string; email?: string } | null;
}

export function CustomersPage({ id, initialQuery, openCustomer, showInLedger }: {
  id: string | null; initialQuery: string; openCustomer: (id: string) => void; showInLedger: (id: string) => void;
}) {
  const [q, setQ] = useState(initialQuery);
  useEffect(() => setQ(initialQuery), [initialQuery]);
  const [list, setList] = useState<Customer[]>([]);
  useEffect(() => {
    const t = setTimeout(() => api<{ customers: Customer[] }>("/v1/customers", { params: { q, limit: 50 } })
      .then((r) => setList(r.customers), () => undefined), 200);
    return () => clearTimeout(t);
  }, [q]);

  return (
    <>
    <header className="pagehead"><h1>Customers</h1>
      <p className="muted">Personal data is encrypted per customer; notes are safe to edit together.</p></header>
    <div className="customers">
      <aside className="card list">
        <label>Find <input value={q} onChange={(e) => setQ(e.target.value)} placeholder="external ref, e.g. cust-0001" /></label>
        <ul role="listbox" aria-label="Customers">
          {list.map((c) => (
            <li key={c.id} role="option" aria-selected={c.id === id}>
              <button className={"link" + (c.id === id ? " strong" : "")} onClick={() => openCustomer(c.id)}>
                {c.external_ref}</button>{c.erased && <span className="badge">erased</span>}
            </li>
          ))}
        </ul>
      </aside>
      {id ? <CustomerDetailView key={id} id={id} showInLedger={showInLedger} />
          : <p className="muted pad">Pick a customer, or open one from an invoice.</p>}
    </div>
    </>
  );
}

function CustomerDetailView({ id, showInLedger }: { id: string; showInLedger: (id: string) => void }) {
  const [c, setC] = useState<CustomerDetail | null>(null);
  const [ar, setAr] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  useEffect(() => {
    api<CustomerDetail>(`/v1/customers/${id}`).then(setC, (e) => setError(String(e)));
    api<{ receivable: string }>(`/v1/balances/${id}`, { params: { on: new Date().toISOString().slice(0, 10) } })
      .then((r) => setAr(r.receivable), () => undefined);
  }, [id]);
  if (error) return <div className="error">{error}</div>;
  if (!c) return <p className="muted pad">Loading…</p>;
  return (
    <div className="detail">
      <section className="card">
        <h2>{c.external_ref} <span className="muted small">{shortId(c.id)}</span></h2>
        <dl className="facts">
          <dt>Name</dt><dd>{c.personal_data?.name ?? (c.erased_at ? <em>erased {when(c.erased_at)}</em> : "—")}</dd>
          <dt>Email</dt><dd>{c.personal_data?.email ?? "—"}</dd>
          <dt>Receivable today</dt><dd className="num">{ar !== null ? money(ar) : "…"}</dd>
        </dl>
        <button onClick={() => showInLedger(c.id)}>Show this customer's ledger</button>
      </section>
      <NotesEditor customerId={c.id} />
    </div>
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
      <header className="row">
        <h2>Notes</h2>
        <span className="muted small">
          version {base.version}{base.updated_by ? `, last saved by ${base.updated_by} ${when(base.updated_at)}` : ""}
        </span>
      </header>
      <label>Your name <input value={who} onChange={(e) => setWho(e.target.value)} size={16} /></label>
      {restored && <p className="info">Restored your unsaved draft from this browser.</p>}
      {remote && !conflict && (
        <p className="warn">{remote.updated_by} saved version {remote.version} at {when(remote.updated_at)} while you were
          editing. {dirty ? "When you save, you will see both versions and choose." : ""}
          {!dirty && <button className="link" onClick={() => { setBase(remote); setText(remote.body); setRemote(null); }}>Load it</button>}
        </p>
      )}
      {!conflict && (
        <>
          <textarea value={text} onChange={(e) => setText(e.target.value)} rows={8} aria-label="Note text" />
          <div className="row">
            <button onClick={() => save(text, base.version)} disabled={!dirty}>Save</button>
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
              <button onClick={() => save(merged, conflict.version)}>Save merged</button></div>
          </div>
        </div>
      )}
    </section>
  );
}
