// Thin typed client for the billing API. The API key lives in localStorage
// (pasted once from `make key`) and goes in the Authorization header.

export const BASE = "/api";

export function getKey(): string | null {
  return localStorage.getItem("apiKey");
}

export function setKey(key: string | null): void {
  if (key) localStorage.setItem("apiKey", key);
  else localStorage.removeItem("apiKey");
}

export class ApiError extends Error {
  constructor(public status: number, public body: any) {
    super(body?.detail ? String(body.detail) : `HTTP ${status}`);
  }
}

export async function api<T>(path: string, init: RequestInit & { params?: Record<string, unknown> } = {}): Promise<T> {
  const { params, ...rest } = init;
  const qs = params
    ? "?" + new URLSearchParams(Object.entries(params).filter(([, v]) => v !== undefined && v !== null && v !== "")
        .map(([k, v]) => [k, String(v)])).toString()
    : "";
  const res = await fetch(BASE + path + qs, {
    ...rest,
    headers: { Authorization: `Bearer ${getKey() ?? ""}`, "Content-Type": "application/json", ...(rest.headers ?? {}) },
  });
  const text = await res.text();
  let body: any = null;
  try {
    body = text ? JSON.parse(text) : null;
  } catch {
    // Not JSON (a proxy page, or a crash answered as plain text): keep the words.
    body = { detail: `${res.status} ${res.statusText || ""}: ${text.slice(0, 200)}`.trim() };
    if (res.ok) throw new ApiError(res.status, body);
  }
  if (!res.ok) throw new ApiError(res.status, body);
  return body as T;
}

// --- Shapes returned by the API ------------------------------------------
export type Entry = [code: string, customerId: string | null, amount: string];

export interface Txn {
  seq: number;
  kind: string;
  effective_date: string;
  recorded_at: string;
  ref_type: string | null;
  ref_id: string | null;
  memo: Record<string, string>;
  hash: string;
  entries: Entry[];
}

export interface LedgerSummary {
  head_seq: number;
  visible_seq: number;
  as_of: string | null;
  first_recorded_at: string | null;
  last_recorded_at: string | null;
}

export interface TxnPage {
  rows: Txn[];
  next_seq: number | null;
  done: boolean;
  scanned_to?: number;
}

export interface Filters {
  kind?: string;
  account?: string;
  customer_id?: string;
  eff_from?: string;
  eff_to?: string;
}

export interface CloseRun {
  id: string;
  month: string;
  status: "running" | "done" | "failed";
  customers_total: number;
  customers_done: number;
  started_at: string;
  finished_at: string | null;
  heartbeat_at: string;
  result_hash: string | null;
  error: string | null;
}

export interface Note {
  body: string;
  version: number;
  updated_by: string;
  updated_at: string | null;
}

// Amounts are shown in the signed-in tenant's number style: Indian grouping
// (lakh, crore: 1,45,03,40,711.18) for INR, the browser's style otherwise.
let displayCurrency = "";
export function setDisplayCurrency(currency: string): void {
  displayCurrency = currency;
}
export const numberLocale = () => (displayCurrency === "INR" ? "en-IN" : undefined);

// Whole units with the currency symbol, for compact tiles: "₹13,15,38,069".
export const moneyWhole = (s: string | number) =>
  displayCurrency
    ? new Intl.NumberFormat(numberLocale(), { style: "currency", currency: displayCurrency, maximumFractionDigits: 0 }).format(Number(s))
    : Math.round(Number(s)).toLocaleString();

export const money = (s: string | number) =>
  Number(s).toLocaleString(numberLocale(), { minimumFractionDigits: 2, maximumFractionDigits: 2 });

export const shortId = (id: string | null | undefined) => (id ? id.slice(0, 8) : "");

export const whenShort = (iso: string | null | undefined) =>
  iso ? new Date(iso).toLocaleString(undefined, { day: "numeric", month: "short", year: "2-digit",
                                                   hour: "2-digit", minute: "2-digit", hour12: false }) : "";

export const when = (iso: string | null | undefined) =>
  iso ? new Date(iso).toLocaleString(undefined, { dateStyle: "medium", timeStyle: "medium" }) : "";
