// App shell: API-key sign-in, sidebar navigation, search, theme, hash routes
// (so a refresh keeps your place).
import { useCallback, useEffect, useState } from "react";
import { api, getKey, setDisplayCurrency, setKey, type Filters } from "./api";
import { ClosePage } from "./ClosePage";
import { CustomersPage } from "./CustomersPage";
import { Dashboard } from "./Dashboard";
import { Assistant } from "./Assistant";
import { Icon } from "./Icon";
import { LedgerPage } from "./LedgerPage";
import { InvoicesPage } from "./InvoicesPage";
import { PaymentsPage } from "./PaymentsPage";

type Route =
  | { page: "overview" }
  | { page: "ledger"; seq: number | null }
  | { page: "invoices" }
  | { page: "payments" }
  | { page: "close"; id: string | null }
  | { page: "customers"; id: string | null; q: string };

function parse(hash: string): Route {
  const [path, query = ""] = hash.replace(/^#/, "").split("?");
  const [, page, a, b] = path.split("/");
  const q = new URLSearchParams(query).get("q") ?? "";
  if (page === "ledger") return { page: "ledger", seq: a === "seq" && b ? Number(b) : null };
  if (page === "invoices") return { page: "invoices" };
  if (page === "payments") return { page: "payments" };
  if (page === "close") return { page: "close", id: a || null };
  if (page === "customers") return { page: "customers", id: a || null, q };
  return { page: "overview" };
}

const NAV: { page: Route["page"]; hash: string; label: string; icon: string }[] = [
  { page: "overview", hash: "#/", label: "Overview", icon: "dashboard" },
  { page: "ledger", hash: "#/ledger", label: "Ledger", icon: "ledger" },
  { page: "invoices", hash: "#/invoices", label: "Invoices", icon: "invoice" },
  { page: "payments", hash: "#/payments", label: "Payments", icon: "payments" },
  { page: "close", hash: "#/close", label: "Period close", icon: "close" },
  { page: "customers", hash: "#/customers", label: "Customers", icon: "customers" },
];

export function App() {
  const [key, setKeyState] = useState(getKey());
  const [tenant, setTenant] = useState<{ name: string; currency: string } | null>(null);
  const [route, setRoute] = useState<Route>(() => parse(location.hash));
  const [asOf, setAsOf] = useState<string | null>(null);
  const [filters, setFilters] = useState<Filters>({});
  const [theme, setTheme] = useState(() => localStorage.getItem("theme") ?? "dark");
  const [search, setSearch] = useState("");
  const [assistantOpen, setAssistantOpen] = useState(false);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if ((e.ctrlKey || e.metaKey) && e.key === "/") { e.preventDefault(); setAssistantOpen((o) => !o); }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);

  useEffect(() => {
    document.documentElement.dataset.theme = theme;
    localStorage.setItem("theme", theme);
  }, [theme]);

  useEffect(() => {
    const onHash = () => setRoute(parse(location.hash));
    window.addEventListener("hashchange", onHash);
    return () => window.removeEventListener("hashchange", onHash);
  }, []);

  useEffect(() => {
    if (!key) return;
    api<{ name: string; currency: string }>("/v1/tenant").then((t) => { setDisplayCurrency(t.currency.trim()); setTenant(t); }, (e) => {
      if (e.status === 401) { setKey(null); setKeyState(null); }
    });
  }, [key]);

  const go = useCallback((hash: string) => { location.hash = hash; }, []);
  const openCustomer = useCallback((id: string) => go(`#/customers/${id}`), [go]);
  const showInLedger = useCallback((id: string) => { setFilters({ customer_id: id }); go("#/ledger"); }, [go]);

  const onSearch = (e: React.FormEvent) => {
    e.preventDefault();
    const s = search.trim();
    if (!s) return;
    const n = Number(s.replace(/[,\s]/g, ""));
    if (Number.isInteger(n) && n > 0) { setFilters({}); go(`#/ledger/seq/${n}`); }
    else go(`#/customers?q=${encodeURIComponent(s)}`);
    setSearch("");
  };

  if (!key) return <SignIn onKey={(k) => { setKey(k); setKeyState(k); }} />;

  const active = route.page;
  return (
    <div className="shell">
      <aside className="sidebar" aria-label="Main">
        <div className="logo"><span className="mark"><Icon name="layers" size={18} /></span> Billing ledger</div>
        <nav>
          {NAV.map((n) => (
            <a key={n.page} href={n.hash} aria-current={active === n.page ? "page" : undefined}
               className={active === n.page ? "on" : ""}>
              <Icon name={n.icon} /> {n.label}
            </a>
          ))}
        </nav>
        <div className="sidefoot">
          <div className="tenant">
            <span className="avatar">{(tenant?.name ?? "?").slice(0, 1)}</span>
            <span><strong>{tenant?.name ?? "…"}</strong><span className="muted small">{tenant?.currency} · API key</span></span>
          </div>
          <button className="ghost" onClick={() => { setKey(null); setKeyState(null); }}><Icon name="logout" size={16} /> Sign out</button>
        </div>
      </aside>
      <div className="content">
        <header className="topbar">
          <form className="search" onSubmit={onSearch} role="search">
            <Icon name="search" size={16} />
            <input value={search} onChange={(e) => setSearch(e.target.value)}
                   placeholder="Go to transaction number, or find a customer by reference…" aria-label="Search" />
          </form>
          <span className="spacer" />
          {asOf && <button className="pill p-past" onClick={() => setAsOf(null)}>Time view on · back to now</button>}
          <button className={assistantOpen ? "primary" : ""} onClick={() => setAssistantOpen(!assistantOpen)}
                  aria-expanded={assistantOpen} title="Ask about your data (Ctrl+/)">
            <Icon name="chat" size={16} /> Ask
          </button>
          <button className="iconbtn" onClick={() => setTheme(theme === "dark" ? "light" : "dark")}
                  aria-label={`Switch to ${theme === "dark" ? "light" : "dark"} theme`}>
            <Icon name={theme === "dark" ? "sun" : "moon"} />
          </button>
        </header>
        <main>
          {active === "overview" && <Dashboard tenantName={tenant?.name ?? ""} go={go} />}
          {active === "ledger" && (
            <LedgerPage asOf={asOf} setAsOf={setAsOf} filters={filters} setFilters={setFilters} openCustomer={openCustomer}
                        title="Ledger" jumpToSeq={route.page === "ledger" ? route.seq : null} />
          )}
          {active === "invoices" && <InvoicesPage openCustomer={openCustomer} />}
          {active === "payments" && <PaymentsPage />}
          {route.page === "close" && <ClosePage runId={route.id} openRun={(id) => go(id ? `#/close/${id}` : "#/close")} />}
          {route.page === "customers" && <CustomersPage id={route.id} initialQuery={route.q} openCustomer={openCustomer}
                                                        showInLedger={showInLedger} />}
        </main>
      </div>
      {assistantOpen && <Assistant onClose={() => setAssistantOpen(false)} />}
    </div>
  );
}

function SignIn({ onKey }: { onKey: (k: string) => void }) {
  const [value, setValue] = useState("");
  const [show, setShow] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const submit = async (e: React.FormEvent) => {
    e.preventDefault();
    setBusy(true);
    setKey(value.trim());
    try {
      await api("/v1/tenant");
      onKey(value.trim());
    } catch {
      setKey(null);
      setError("That key was not accepted. Check it, or create a new one with make key.");
    } finally {
      setBusy(false);
    }
  };
  return (
    <div className="signin-page">
      <section className="signin-left">
        <div className="logo dark"><span className="mark"><Icon name="layers" size={18} /></span>
          <span>Billing ledger<small>Ledger · Billing · Close</small></span></div>
        <form className="signin-card" onSubmit={submit}>
          <h1>Welcome back</h1>
          <p className="muted">Sign in with your organisation's API key.</p>
          <label className="field">
            <Icon name="key" size={16} />
            <input type={show ? "text" : "password"} value={value} onChange={(e) => setValue(e.target.value)}
                   placeholder="API key" autoFocus aria-label="API key" autoComplete="off" />
            <button type="button" className="link small" onClick={() => setShow(!show)}>{show ? "Hide" : "Show"}</button>
          </label>
          <button className="primary" disabled={!value.trim() || busy}>{busy ? "Checking…" : <>Sign in <Icon name="arrow" size={16} /></>}</button>
          {error && <p className="error">{error}</p>}
          <p className="muted small">No key yet? An administrator creates one with <code>make key TENANT="…"</code>. Only its
            hash is stored.</p>
        </form>
        <p className="muted small secure"><Icon name="lock" size={14} /> Each organisation only ever sees its own data.</p>
      </section>
      <section className="signin-right" aria-hidden="true">
        <h2>A ledger you can<br /><span>prove.</span></h2>
        <p>Usage, invoices, payments and month-end close, on a ledger that survives crashes and shows any tampering.</p>
        <div className="art">
          <div className="tile t1"><Icon name="ledger" size={16} /> Ledger <span className="bars"><i /><i /><i /><i /></span></div>
          <div className="tile t2"><Icon name="shield" size={16} /> Chain verified</div>
          <div className="tile t3"><Icon name="close" size={16} /> Close 1,500 / 1,500</div>
          <div className="core"><Icon name="layers" size={44} /></div>
        </div>
        <ul className="feats">
          <li><Icon name="shield" /> Tamper-evident</li>
          <li><Icon name="bolt" /> Survives crashes</li>
          <li><Icon name="clock" /> Live month-end</li>
          <li><Icon name="lock" /> Isolated per client</li>
        </ul>
      </section>
    </div>
  );
}
