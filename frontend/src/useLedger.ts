// Loads ledger rows for the virtual scroller.
//
// Unfiltered: row i is transaction seq i+1, so the rows in view map straight
// to pages of PAGE seqs, fetched on demand and kept in a bounded cache. Any
// position in millions of rows costs one small request.
//
// Filtered: matches cannot be addressed by position, so they load forward
// with a cursor (next_seq) as the user nears the end of what is loaded. The
// server scans a bounded window per request, so a rare filter keeps making
// progress ("scanned to seq N") instead of hanging.
import { useCallback, useEffect, useRef, useState } from "react";
import { api, type Filters, type Txn, type TxnPage } from "./api";

const PAGE = 100;
const MAX_PAGES = 300;

export interface LedgerRows {
  total: number;              // rows the scroller should show
  row: (index: number) => Txn | undefined;
  onRange: (first: number, last: number) => void;
  loading: boolean;
  done: boolean;
  scannedTo: number;
  error: string | null;
  filtered: boolean;
}

export function useLedger(visibleSeq: number, filters: Filters): LedgerRows {
  const filtered = Object.values(filters).some((v) => v);
  const key = JSON.stringify({ visibleSeq, filters });
  const [, force] = useState(0);
  const [error, setError] = useState<string | null>(null);
  const gen = useRef(0);

  // Unfiltered page cache: page number -> rows (Map keeps insertion order for eviction).
  const pages = useRef(new Map<number, Txn[]>());
  const inflight = useRef(new Set<number>());

  // Filtered accumulation.
  const matches = useRef<Txn[]>([]);
  const cursor = useRef<number | null>(1);
  const [scannedTo, setScannedTo] = useState(0);
  const [loading, setLoading] = useState(false);
  const wanted = useRef(0);
  const lastRange = useRef<[number, number] | null>(null);

  // Start over whenever the view changes (filters, time view).
  useEffect(() => {
    gen.current += 1;
    pages.current.clear();
    inflight.current.clear();
    matches.current = [];
    cursor.current = 1;
    wanted.current = 60;
    setScannedTo(0);
    setError(null);
    force((n) => n + 1);
    if (filtered) void loadMore(gen.current);
    // The scroller's effects run before this one (children first), so its
    // request for the rows in view was made against the old view and has just
    // been discarded. Ask again for the same range under the new view.
    else if (lastRange.current) requestPages(lastRange.current[0], lastRange.current[1], gen.current);
  }, [key]); // eslint-disable-line react-hooks/exhaustive-deps

  const fetchPage = useCallback(async (p: number, g: number) => {
    if (pages.current.has(p) || inflight.current.has(p)) return;
    inflight.current.add(p);
    try {
      const res = await api<TxnPage>("/v1/ledger/transactions",
        { params: { from_seq: p * PAGE + 1, limit: PAGE, upto_seq: visibleSeq } });
      if (g !== gen.current) return;
      pages.current.set(p, res.rows);
      while (pages.current.size > MAX_PAGES) pages.current.delete(pages.current.keys().next().value!);
      force((n) => n + 1);
    } catch (e) {
      if (g === gen.current) setError(String(e));
    } finally {
      inflight.current.delete(p);
    }
  }, [visibleSeq]);

  const loadMore = useCallback(async (g: number) => {
    if (cursor.current === null) return;
    setLoading(true);
    try {
      // Keep going until enough rows are loaded or the ledger is exhausted.
      while (g === gen.current && cursor.current !== null && matches.current.length < wanted.current) {
        const res: TxnPage = await api<TxnPage>("/v1/ledger/transactions",
          { params: { ...filters, from_seq: cursor.current, limit: 200, upto_seq: visibleSeq } });
        if (g !== gen.current) return;
        matches.current = matches.current.concat(res.rows);
        cursor.current = res.next_seq;
        setScannedTo(res.scanned_to ?? 0);
        force((n) => n + 1);
      }
    } catch (e) {
      if (g === gen.current) setError(String(e));
    } finally {
      if (g === gen.current) setLoading(false);
    }
  }, [filters, visibleSeq]);

  function requestPages(first: number, last: number, g: number) {
    for (let p = Math.floor(first / PAGE); p <= Math.floor((last + PAGE) / PAGE); p++) {
      if (p * PAGE < visibleSeq) void fetchPage(p, g);
    }
  }

  const onRange = useCallback((first: number, last: number) => {
    const g = gen.current;
    lastRange.current = [first, last];
    if (!filtered) {
      requestPages(first, last, g);
    } else if (last + 60 > matches.current.length && cursor.current !== null && !loading) {
      wanted.current = last + 120;
      void loadMore(g);
    }
  }, [filtered, fetchPage, loadMore, loading, visibleSeq]);

  const row = (i: number) => {
    if (filtered) return matches.current[i];
    const page = pages.current.get(Math.floor(i / PAGE));
    return page?.[i % PAGE];
  };

  const done = filtered ? cursor.current === null : true;
  const total = filtered ? matches.current.length + (done ? 0 : 1) : visibleSeq;
  return { total, row, onRange, loading, done, scannedTo, error, filtered };
}
