// The assistant panel: ask questions about this tenant's billing data.
// Answers come from the ledger through retrieval and answer templates on the
// server (no AI model). They stream as server-sent events: status, tool
// (what was looked up), text, suggest (follow-up questions), done, error.
// The chat is kept in sessionStorage so it survives a reload.
import { Fragment, ReactNode, useEffect, useRef, useState } from "react";
import { ApiError, BASE, getKey } from "./api";
import { Icon } from "./Icon";

interface Shown { role: "user" | "assistant"; text: string; tools: string[]; suggest?: string[]; error?: boolean }

const SUGGESTIONS = [
  "How much did we bill and collect in the last three months?",
  "Which customers owe us the most right now?",
  "Explain invoice lines and tiers on our latest invoice",
  "Is anything wrong in the payment reconciliation?",
];

const storeKey = () => `assistant:${(getKey() ?? "").slice(-8)}`;

export function Assistant({ onClose }: { onClose: () => void }) {
  const saved = JSON.parse(sessionStorage.getItem(storeKey()) ?? "null") as { shown: Shown[] } | null;
  const [shown, setShown] = useState<Shown[]>(saved?.shown ?? []);
  const [input, setInput] = useState("");
  const [busy, setBusy] = useState(false);
  const [status, setStatus] = useState<string | null>(null);
  const abort = useRef<AbortController | null>(null);
  const chat = useRef<HTMLDivElement>(null);
  const box = useRef<HTMLTextAreaElement>(null);

  useEffect(() => { box.current?.focus(); }, []);
  useEffect(() => {                       // scroll only the chat, never the page or the panel
    if (chat.current) chat.current.scrollTop = chat.current.scrollHeight;
  }, [shown, status]);
  useEffect(() => {
    if (!busy) sessionStorage.setItem(storeKey(), JSON.stringify({ shown: shown.slice(-40) }));
  }, [busy, shown]);
  useEffect(() => () => abort.current?.abort(), []);

  const patchLast = (f: (m: Shown) => Shown) =>
    setShown((s) => [...s.slice(0, -1), f(s[s.length - 1])]);

  const ask = async (question: string) => {
    const q = question.trim();
    if (!q || busy) return;
    setInput("");
    setBusy(true);
    setStatus("Looking it up…");
    setShown((s) => [...s, { role: "user", text: q, tools: [] }, { role: "assistant", text: "", tools: [] }]);
    abort.current = new AbortController();
    try {
      const res = await fetch(`${BASE}/v1/assistant`, {
        method: "POST", signal: abort.current.signal,
        headers: { Authorization: `Bearer ${getKey()}`, "Content-Type": "application/json" },
        body: JSON.stringify({ question: q }),
      });
      if (!res.ok || !res.body) {
        const body = await res.json().catch(() => ({}));
        throw new ApiError(res.status, body);
      }
      const reader = res.body.getReader();
      const decoder = new TextDecoder();
      let buf = "";
      for (;;) {
        const { value, done } = await reader.read();
        if (done) break;
        buf += decoder.decode(value, { stream: true });
        let cut: number;
        while ((cut = buf.indexOf("\n\n")) >= 0) {
          const line = buf.slice(0, cut);
          buf = buf.slice(cut + 2);
          if (!line.startsWith("data: ")) continue;
          const ev = JSON.parse(line.slice(6));
          if (ev.type === "text") { setStatus(null); patchLast((m) => ({ ...m, text: m.text + ev.text })); }
          else if (ev.type === "status") setStatus(ev.text);
          else if (ev.type === "tool") patchLast((m) => ({ ...m, tools: [...m.tools, ev.name] }));
          else if (ev.type === "suggest") patchLast((m) => ({ ...m, suggest: ev.items }));
          else if (ev.type === "error") patchLast((m) => ({ ...m, text: m.text + (m.text ? "\n\n" : "") + ev.message, error: true }));
        }
      }
    } catch (e) {
      if ((e as Error).name !== "AbortError")
        patchLast((m) => ({ ...m, text: e instanceof ApiError ? e.message : String(e), error: true }));
    } finally {
      setBusy(false);
      setStatus(null);
      box.current?.focus();
    }
  };

  const reset = () => { abort.current?.abort(); setShown([]); };

  return (
    <aside className="askpanel" role="dialog" aria-label="Assistant"
           onKeyDown={(e) => { if (e.key === "Escape") onClose(); }}>
      <header>
        <span className="mark"><Icon name="chat" size={16} /></span>
        <div><strong>Assistant</strong><span className="muted small">Answers from your ledger · no AI, nothing leaves the system</span></div>
        <span className="spacer" />
        {shown.length > 0 && <button className="ghost small" onClick={reset}>New chat</button>}
        <button className="iconbtn" onClick={onClose} aria-label="Close assistant"><Icon name="x" size={16} /></button>
      </header>
      <div className="chat" aria-live="polite" ref={chat}>
        {shown.length === 0 && (
          <div className="empty">
            <p className="muted">Ask about customers, invoices, balances, closes or reconciliation. Answers are read
              straight from your ledger, exact to the paisa, and nothing is ever changed.</p>
            {SUGGESTIONS.map((s) => <button key={s} className="suggest" onClick={() => ask(s)}>{s}</button>)}
          </div>
        )}
        {shown.map((m, i) => (
          <div key={i} className={`msg ${m.role}${m.error ? " err" : ""}`}>
            {m.tools.length > 0 && (
              <div className="tools"><span className="muted small">Looked up:</span>
                {m.tools.map((t, j) => <span key={j} className="badge"><Icon name="check" size={12} /> {t}</span>)}</div>
            )}
            {m.text ? <Markdown text={m.text} /> : (busy && i === shown.length - 1 ? null : <p className="muted">—</p>)}
            {m.suggest && i === shown.length - 1 && !busy && (
              <div className="followups">{m.suggest.map((s) => <button key={s} className="suggest small" onClick={() => ask(s)}>{s}</button>)}</div>
            )}
          </div>
        ))}
        {status && <div className="msg assistant status"><span className="dots" /> {status}</div>}
      </div>
      <form className="ask" onSubmit={(e) => { e.preventDefault(); ask(input); }}>
        <textarea ref={box} value={input} rows={2} placeholder="Ask a question…  (Enter to send, Shift+Enter for a new line)"
                  onChange={(e) => setInput(e.target.value)}
                  onKeyDown={(e) => { if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); ask(input); } }} />
        {busy
          ? <button type="button" onClick={() => abort.current?.abort()}>Stop</button>
          : <button type="submit" className="primary" disabled={!input.trim()} aria-label="Send"><Icon name="send" size={16} /></button>}
      </form>
    </aside>
  );
}

// A small, safe Markdown renderer: paragraphs, lists, tables, **bold**, `code`.
// Builds React elements (never HTML strings), so model output can't inject markup.
function inline(s: string): ReactNode[] {
  return s.split(/(\*\*[^*]+\*\*|`[^`]+`)/g).map((part, i) =>
    part.startsWith("**") && part.endsWith("**") ? <strong key={i}>{part.slice(2, -2)}</strong>
      : part.startsWith("`") && part.endsWith("`") ? <code key={i}>{part.slice(1, -1)}</code>
        : <Fragment key={i}>{part}</Fragment>);
}

function Markdown({ text }: { text: string }) {
  const blocks: ReactNode[] = [];
  const lines = text.split("\n");
  for (let i = 0; i < lines.length;) {
    const line = lines[i];
    if (!line.trim()) { i++; continue; }
    if (/^\s*\|/.test(line)) {
      const rows: string[][] = [];
      while (i < lines.length && /^\s*\|/.test(lines[i])) {
        const cells = lines[i].trim().replace(/^\||\|$/g, "").split("|").map((c) => c.trim());
        if (!cells.every((c) => /^:?-+:?$/.test(c))) rows.push(cells);
        i++;
      }
      const [head, ...body] = rows;
      blocks.push(
        <div className="mdtable" key={i}><table>
          <thead><tr>{head.map((c, j) => <th key={j}>{inline(c)}</th>)}</tr></thead>
          <tbody>{body.map((r, k) => <tr key={k}>{r.map((c, j) => <td key={j}>{inline(c)}</td>)}</tr>)}</tbody>
        </table></div>);
    } else if (/^\s*([-*]|\d+\.)\s/.test(line)) {
      const ordered = /^\s*\d+\./.test(line);
      const items: string[] = [];
      while (i < lines.length && /^\s*([-*]|\d+\.)\s/.test(lines[i])) items.push(lines[i++].replace(/^\s*([-*]|\d+\.)\s/, ""));
      const L = ordered ? "ol" : "ul";
      blocks.push(<L key={i}>{items.map((it, j) => <li key={j}>{inline(it)}</li>)}</L>);
    } else if (/^#{1,4}\s/.test(line)) {
      blocks.push(<h4 key={i}>{inline(line.replace(/^#+\s/, ""))}</h4>);
      i++;
    } else {
      const para: string[] = [];
      while (i < lines.length && lines[i].trim() && !/^\s*(\||[-*]\s|\d+\.\s|#)/.test(lines[i])) para.push(lines[i++]);
      blocks.push(<p key={i}>{inline(para.join(" "))}</p>);
    }
  }
  return <>{blocks}</>;
}
