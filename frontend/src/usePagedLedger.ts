// Ledger rows one page at a time.
//
// Unfiltered, row i is transaction seq i+1, so page p is simply seqs
// (p-1)*size+1 .. p*size: exact page count, any page in one request.
//
// Filtered, matches cannot be counted without scanning the whole ledger, so
// pages go forward from a cursor: page p+1 starts after the last match of
// page p. Pages already visited are remembered, so Previous is instant and
// you can jump back to any of them; the total stays unknown ("more after").
import { useEffect, useRef, useState } from "react";
import { api, type Filters, type Txn, type TxnPage } from "./api";

export interface LedgerPage {
  rows: Txn[];
  total: number | null;
  pages: number | null;
  hasNext: boolean;
  loading: boolean;
  error: string | null;
  scannedTo: number;
}

export function usePagedLedger(visibleSeq: number, filters: Filters, page: number, size: number): LedgerPage {
  const filtered = Object.values(filters).some((v) => v);
  const viewKey = JSON.stringify({ visibleSeq, filters, size });
  const cursors = useRef(new Map<number, number>());      // page -> first seq to scan from
  const doneAt = useRef<number | null>(null);             // last page, once the end is reached
  const lastKey = useRef("");
  const [state, setState] = useState<LedgerPage>({ rows: [], total: null, pages: null, hasNext: false, loading: true,
                                                   error: null, scannedTo: 0 });

  useEffect(() => {
    if (lastKey.current !== viewKey) {                   // a new view: forget cursors
      lastKey.current = viewKey;
      cursors.current = new Map([[1, 1]]);
      doneAt.current = null;
    }
    if (!visibleSeq) { setState((s) => ({ ...s, rows: [], loading: false })); return; }
    let live = true;
    setState((s) => ({ ...s, loading: true }));
    (async () => {
      if (!filtered) {
        const res = await api<TxnPage>("/v1/ledger/transactions",
          { params: { from_seq: (page - 1) * size + 1, limit: size, upto_seq: visibleSeq } });
        const pages = Math.max(1, Math.ceil(visibleSeq / size));
        if (live) setState({ rows: res.rows, total: visibleSeq, pages, hasNext: page < pages, loading: false, error: null, scannedTo: 0 });
        return;
      }
      // Filtered: walk forward from the nearest known cursor to this page.
      let p = Math.max(...[...cursors.current.keys()].filter((k) => k <= page));
      let rows: Txn[] = [];
      let done = false;
      while (live) {
        let from = cursors.current.get(p)!;
        rows = [];
        done = false;
        while (live && rows.length < size) {
          const res: TxnPage = await api<TxnPage>("/v1/ledger/transactions",
            { params: { ...filters, from_seq: from, limit: size - rows.length, upto_seq: visibleSeq } });
          rows = rows.concat(res.rows);
          if (live) setState((s) => ({ ...s, scannedTo: res.scanned_to ?? s.scannedTo }));
          if (res.next_seq === null) { done = true; break; }
          from = res.next_seq;
        }
        if (!done) cursors.current.set(p + 1, rows[rows.length - 1].seq + 1);
        else doneAt.current = p;
        if (p >= page || done) break;
        p += 1;
      }
      if (live) setState({ rows, total: null, pages: done ? p : null, hasNext: !done, loading: false, error: null,
                           scannedTo: 0 });
    })().catch((e) => live && setState((s) => ({ ...s, loading: false, error: String(e) })));
    return () => { live = false; };
  }, [viewKey, page]); // eslint-disable-line react-hooks/exhaustive-deps

  return state;
}
