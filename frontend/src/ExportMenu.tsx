// "Export" button: CSV or Excel. Asks the API for a short-lived signed link,
// then lets the browser download it natively (no file held in the page).
import { useEffect, useRef, useState } from "react";
import { api, ApiError, BASE } from "./api";
import { Icon } from "./Icon";

interface Props {
  dataset: "ledger" | "invoices" | "customers" | "payments";
  params?: Record<string, unknown>;
  note?: string;              // e.g. how many rows the export will contain
}

export function ExportMenu({ dataset, params, note }: Props) {
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const box = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (!open) return;
    const close = (e: MouseEvent) => { if (!box.current?.contains(e.target as Node)) setOpen(false); };
    const esc = (e: KeyboardEvent) => { if (e.key === "Escape") setOpen(false); };
    window.addEventListener("mousedown", close);
    window.addEventListener("keydown", esc);
    return () => { window.removeEventListener("mousedown", close); window.removeEventListener("keydown", esc); };
  }, [open]);

  const go = async (format: "csv" | "xlsx") => {
    setBusy(format);
    setError(null);
    try {
      const link = await api<{ url: string; filename: string }>("/v1/exports",
        { method: "POST", body: JSON.stringify({ dataset, format, params: params ?? {} }) });
      const a = document.createElement("a");
      a.href = BASE + link.url;
      a.download = link.filename;
      document.body.appendChild(a);
      a.click();
      a.remove();
      setOpen(false);
    } catch (e) {
      setError(e instanceof ApiError ? e.message : String(e));
    } finally {
      setBusy(null);
    }
  };

  return (
    <div className="exportmenu" ref={box}>
      <button onClick={() => setOpen(!open)} aria-haspopup="menu" aria-expanded={open}>
        <Icon name="download" size={15} /> Export
      </button>
      {open && (
        <div className="menu" role="menu">
          <button role="menuitem" onClick={() => go("csv")} disabled={!!busy}>
            <strong>CSV</strong><span className="muted small">Any size · opens in Excel, Sheets, Numbers</span>
          </button>
          <button role="menuitem" onClick={() => go("xlsx")} disabled={!!busy}>
            <strong>Excel (.xlsx)</strong><span className="muted small">Up to 1,048,575 rows</span>
          </button>
          {note && <p className="muted small menu-note">{note}</p>}
          {busy && <p className="muted small menu-note">Preparing {busy.toUpperCase()}… large Excel files take a while</p>}
          {error && <p className="error small menu-note">{error}</p>}
        </div>
      )}
    </div>
  );
}
