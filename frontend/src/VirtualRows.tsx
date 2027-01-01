// A virtual scroller for millions of fixed-height rows.
//
// Browsers cap an element's height (Chrome ~33M px, Firefox ~17M px), so a
// 2.7M-row list cannot be one tall div. Instead we keep the position ourselves
// (`top`, a row index, fractional while scrolling) and render only the rows in
// view. The wheel moves `top` by exact rows; a separate native scrollbar shows
// where we are and can be dragged to jump anywhere (scaled when the list is
// too tall for the browser).
//
// Keyboard: Up/Down, PageUp/PageDown, Home/End move the selection and keep it
// in view; Enter opens it. The grid has ARIA row semantics.
import { useCallback, useEffect, useLayoutEffect, useRef, useState, type ReactNode } from "react";

const MAX_SCROLL_PX = 8_000_000;

interface Props {
  total: number;
  rowHeight: number;
  selected: number | null;
  onSelect: (index: number) => void;
  onOpen: (index: number) => void;
  onRange: (first: number, last: number) => void;
  renderRow: (index: number, selected: boolean) => ReactNode;
  header: ReactNode;
  label: string;
  jumpTo?: { index: number; nonce: number } | null;
}

export function VirtualRows({ total, rowHeight, selected, onSelect, onOpen, onRange, renderRow, header, label,
                              jumpTo }: Props) {
  const viewport = useRef<HTMLDivElement>(null);
  const bar = useRef<HTMLDivElement>(null);
  const [height, setHeight] = useState(400);
  const [top, setTop] = useState(0);
  const syncingBar = useRef(false);

  const visible = Math.max(1, Math.floor(height / rowHeight));
  const maxTop = Math.max(0, total - visible);
  const clamp = useCallback((t: number) => Math.min(Math.max(0, t), maxTop), [maxTop]);

  // Track the viewport's size.
  useLayoutEffect(() => {
    const el = viewport.current;
    if (!el) return;
    const ro = new ResizeObserver(() => setHeight(el.clientHeight));
    ro.observe(el);
    setHeight(el.clientHeight);
    return () => ro.disconnect();
  }, []);

  // A shorter list (filter, time view) may leave us past the end.
  useEffect(() => setTop((t) => clamp(t)), [clamp]);

  // Wheel moves exact rows. Must be a non-passive listener to prevent page scroll.
  useEffect(() => {
    const el = viewport.current;
    if (!el) return;
    const onWheel = (e: WheelEvent) => {
      e.preventDefault();
      const rows = e.deltaMode === 1 ? e.deltaY : e.deltaY / rowHeight;
      setTop((t) => clamp(t + rows));
    };
    el.addEventListener("wheel", onWheel, { passive: false });
    return () => el.removeEventListener("wheel", onWheel);
  }, [clamp, rowHeight]);

  // Keep the native scrollbar in step with `top`, and let dragging it set `top`.
  const spacer = Math.min(total * rowHeight, MAX_SCROLL_PX);
  useEffect(() => {
    const b = bar.current;
    if (!b) return;
    const range = b.scrollHeight - b.clientHeight;
    const want = maxTop > 0 ? (top / maxTop) * range : 0;
    if (Math.abs(b.scrollTop - want) > 1) {
      syncingBar.current = true;
      b.scrollTop = want;
    }
  }, [top, maxTop, spacer]);
  const onBarScroll = () => {
    if (syncingBar.current) {
      syncingBar.current = false;
      return;
    }
    const b = bar.current!;
    const range = b.scrollHeight - b.clientHeight;
    setTop(clamp(range > 0 ? (b.scrollTop / range) * maxTop : 0));
  };

  const first = Math.floor(top);
  const last = Math.min(total - 1, first + visible);
  useEffect(() => {
    if (total > 0) onRange(first, last);
  }, [first, last, total, onRange]);

  // Jump requests from outside (go to seq).
  useEffect(() => {
    if (!jumpTo) return;
    setTop(clamp(jumpTo.index - Math.floor(visible / 3)));
    onSelect(jumpTo.index);
    viewport.current?.focus();
  }, [jumpTo]); // eslint-disable-line react-hooks/exhaustive-deps

  const moveSelection = (to: number) => {
    const i = Math.min(Math.max(0, to), total - 1);
    onSelect(i);
    setTop((t) => (i < t ? i : i > t + visible - 1 ? clamp(i - visible + 1) : t));
  };

  const onKey = (e: React.KeyboardEvent) => {
    if (total === 0) return;
    const cur = selected ?? first;
    const keys: Record<string, () => void> = {
      ArrowDown: () => moveSelection(cur + 1),
      ArrowUp: () => moveSelection(cur - 1),
      PageDown: () => moveSelection(cur + visible),
      PageUp: () => moveSelection(cur - visible),
      Home: () => moveSelection(0),
      End: () => moveSelection(total - 1),
      Enter: () => selected !== null && onOpen(selected),
    };
    if (keys[e.key]) {
      e.preventDefault();
      keys[e.key]();
    }
  };

  const offset = -(top - first) * rowHeight;
  const rows: ReactNode[] = [];
  for (let i = first; i <= last; i++) {
    rows.push(
      <div key={i} id={`row-${i}`} role="row" aria-rowindex={i + 1} aria-selected={selected === i}
           className={"vrow" + (selected === i ? " selected" : "")}
           style={{ top: offset + (i - first) * rowHeight, height: rowHeight }}
           onClick={() => { onSelect(i); viewport.current?.focus(); }}
           onDoubleClick={() => onOpen(i)}>
        {renderRow(i, selected === i)}
      </div>,
    );
  }

  return (
    <div className="vgrid" role="grid" aria-label={label} aria-rowcount={total}>
      <div className="vhead" role="row">{header}</div>
      <div className="vbody">
        <div ref={viewport} className="vviewport" tabIndex={0} onKeyDown={onKey}
             aria-activedescendant={selected !== null ? `row-${selected}` : undefined}>
          {total === 0 ? <div className="empty">Nothing to show</div> : rows}
        </div>
        <div ref={bar} className="vbar" onScroll={onBarScroll} aria-hidden="true">
          <div style={{ height: spacer + (bar.current?.clientHeight ?? 0) }} />
        </div>
      </div>
    </div>
  );
}
