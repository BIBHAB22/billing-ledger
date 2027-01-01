// App shell: API-key sign-in, hash routes (so a refresh keeps your place), nav.
import { useCallback, useEffect, useState } from "react";
import { api, getKey, setKey, type Filters } from "./api";
import { ClosePage } from "./ClosePage";
import { CustomersPage } from "./CustomersPage";
import { LedgerPage } from "./LedgerPage";

type Route = { page: "ledger" } | { page: "close"; id: string | null } | { page: "customers"; id: string | null };

function parse(hash: string): Route {
  const [, page, id] = hash.replace(/^#/, "").split("/");
  if (page === "close") return { page: "close", id: id || null };
  if (page === "customers") return { page: "customers", id: id || null };
  return { page: "ledger" };
}

export function App() {
  const [key, setKeyState] = useState(getKey());
  const [tenant, setTenant] = useState<{ name: string; currency: string } | null>(null);
  const [route, setRoute] = useState<Route>(() => parse(location.hash));
  const [asOf, setAsOf] = useState<string | null>(null);
  const [filters, setFilters] = useState<Filters>({});

  useEffect(() => {
    const onHash = () => setRoute(parse(location.hash));
    window.addEventListener("hashchange", onHash);
    return () => window.removeEventListener("hashchange", onHash);
  }, []);

  useEffect(() => {
    if (!key) return;
    api<{ name: string; currency: string }>("/v1/tenant").then(setTenant, (e) => {
      if (e.status === 401) { setKey(null); setKeyState(null); }
    });
  }, [key]);

  const go = (hash: string) => { location.hash = hash; };
  const openCustomer = useCallback((id: string) => go(`#/customers/${id}`), []);
  const showInLedger = useCallback((id: string) => { setFilters({ customer_id: id }); go("#/ledger"); }, []);

  if (!key) return <SignIn onKey={(k) => { setKey(k); setKeyState(k); }} />;

  return (
    <div className="app">
      <nav className="top" aria-label="Main">
        <strong className="brand">Billing ledger</strong>
        <a href="#/ledger" aria-current={route.page === "ledger" ? "page" : undefined}>Ledger</a>
        <a href="#/close" aria-current={route.page === "close" ? "page" : undefined}>Period close</a>
        <a href="#/customers" aria-current={route.page === "customers" ? "page" : undefined}>Customers</a>
        <span className="spacer" />
        {asOf && <span className="pill p-past">time view on</span>}
        <span className="muted">{tenant ? `${tenant.name} · ${tenant.currency}` : ""}</span>
        <button className="link" onClick={() => { setKey(null); setKeyState(null); }}>Sign out</button>
      </nav>
      <main>
        {route.page === "ledger" && <LedgerPage asOf={asOf} setAsOf={setAsOf} filters={filters} setFilters={setFilters}
                                                openCustomer={openCustomer} />}
        {route.page === "close" && <ClosePage runId={route.id} openRun={(id) => go(id ? `#/close/${id}` : "#/close")} />}
        {route.page === "customers" && <CustomersPage id={route.id} openCustomer={openCustomer} showInLedger={showInLedger} />}
      </main>
    </div>
  );
}

function SignIn({ onKey }: { onKey: (k: string) => void }) {
  const [value, setValue] = useState("");
  const [error, setError] = useState<string | null>(null);
  const submit = async (e: React.FormEvent) => {
    e.preventDefault();
    setKey(value.trim());
    try {
      await api("/v1/tenant");
      onKey(value.trim());
    } catch {
      setKey(null);
      setError("That key was not accepted.");
    }
  };
  return (
    <form className="signin card" onSubmit={submit}>
      <h1>Billing ledger</h1>
      <p>Paste an API key. Create one with <code>make key TENANT="Northwind Analytics"</code>.</p>
      <input value={value} onChange={(e) => setValue(e.target.value)} placeholder="API key" autoFocus aria-label="API key" />
      <button disabled={!value.trim()}>Sign in</button>
      {error && <p className="error">{error}</p>}
    </form>
  );
}
