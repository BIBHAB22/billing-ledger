// Hand-written SVG charts: a sparkline for stat tiles, and a monthly area chart
// with a crosshair tooltip. One series each, so no legend; the series colour
// (--series) was checked for contrast on both themes' surfaces.
import { useId, useLayoutEffect, useMemo, useRef, useState } from "react";
import { money, numberLocale } from "./api";

export function Sparkline({ values, label }: { values: number[]; label: string }) {
  const id = useId();
  const w = 96, h = 32;
  const max = Math.max(...values, 0), min = Math.min(...values, 0);
  const span = max - min || 1;
  const pts = values.map((v, i) => [(i / Math.max(values.length - 1, 1)) * w, h - 2 - ((v - min) / span) * (h - 4)]);
  const line = pts.map(([x, y], i) => `${i ? "L" : "M"}${x.toFixed(1)},${y.toFixed(1)}`).join("");
  return (
    <svg width={w} height={h} viewBox={`0 0 ${w} ${h}`} role="img" aria-label={label} className="spark">
      <defs>
        <linearGradient id={id} x1="0" x2="0" y1="0" y2="1">
          <stop offset="0" stopColor="var(--series)" stopOpacity="0.35" />
          <stop offset="1" stopColor="var(--series)" stopOpacity="0" />
        </linearGradient>
      </defs>
      <path d={`${line}L${w},${h}L0,${h}Z`} fill={`url(#${id})`} />
      <path d={line} fill="none" stroke="var(--series)" strokeWidth="2" strokeLinejoin="round" strokeLinecap="round" />
    </svg>
  );
}

const MONTH = new Intl.DateTimeFormat(undefined, { month: "short", year: "2-digit", timeZone: "UTC" });
// Axis labels: "2 Cr" / "50 L" for INR, "8m" / "600" otherwise.
const compact = { format: (v: number) => new Intl.NumberFormat(numberLocale(), { notation: "compact", maximumFractionDigits: 1 }).format(v) };

export function AreaChart({ months, values, currency, fill = false }: {
  months: string[]; values: number[]; currency: string; fill?: boolean;
}) {
  const id = useId();
  const box = useRef<SVGSVGElement>(null);
  const wrap = useRef<HTMLDivElement>(null);
  const [hover, setHover] = useState<number | null>(null);
  // Draw at the real width, so text stays 11px whatever the card's size.
  // With fill, the chart takes the height its container gives it (a page
  // that must not scroll); otherwise a fixed height.
  const [W, setW] = useState(720);
  const [FH, setFH] = useState(240);
  useLayoutEffect(() => {
    const el = wrap.current;
    if (!el) return;
    const measure = () => { setW(Math.max(280, Math.round(el.clientWidth))); setFH(Math.max(140, Math.round(el.clientHeight))); };
    const ro = new ResizeObserver(measure);
    ro.observe(el);
    measure();
    return () => ro.disconnect();
  }, []);
  const H = fill ? FH : W < 520 ? 200 : 240, L = 48, R = 14, T = 12, B = 28;
  const max = useMemo(() => niceMax(Math.max(...values, 1)), [values]);
  const x = (i: number) => L + (i / Math.max(values.length - 1, 1)) * (W - L - R);
  const y = (v: number) => T + (1 - v / max) * (H - T - B);
  const line = values.map((v, i) => `${i ? "L" : "M"}${x(i).toFixed(1)},${y(v).toFixed(1)}`).join("");
  const ticks = [0, 0.25, 0.5, 0.75, 1].map((f) => f * max);

  const onMove = (e: React.MouseEvent) => {
    const r = box.current!.getBoundingClientRect();
    const px = ((e.clientX - r.left) / r.width) * W;
    const i = Math.round(((px - L) / (W - L - R)) * (values.length - 1));
    setHover(Math.min(Math.max(i, 0), values.length - 1));
  };

  return (
    <div className={"chartwrap" + (fill ? " fill" : "")} ref={wrap}>
      <svg ref={box} viewBox={`0 0 ${W} ${H}`} className="area" role="img"
           aria-label={`Revenue by month, ${months.length} months`} onMouseMove={onMove} onMouseLeave={() => setHover(null)}>
        <defs>
          <linearGradient id={id} x1="0" x2="0" y1="0" y2="1">
            <stop offset="0" stopColor="var(--series)" stopOpacity="0.32" />
            <stop offset="1" stopColor="var(--series)" stopOpacity="0" />
          </linearGradient>
        </defs>
        {ticks.map((t) => (
          <g key={t}>
            <line x1={L} x2={W - R} y1={y(t)} y2={y(t)} className="grid" />
            <text x={L - 8} y={y(t) + 4} textAnchor="end" className="tick">{compact.format(t)}</text>
          </g>
        ))}
        {months.map((m, i) => labelAt(i, months.length, W) && (
          <text key={m} x={x(i)} y={H - 8} className="tick"
                textAnchor={i === 0 ? "start" : i === months.length - 1 ? "end" : "middle"}>{MONTH.format(new Date(m))}</text>
        ))}
        <path d={`${line}L${x(values.length - 1)},${y(0)}L${x(0)},${y(0)}Z`} fill={`url(#${id})`} />
        <path d={line} fill="none" stroke="var(--series)" strokeWidth="2" strokeLinejoin="round" strokeLinecap="round" />
        {hover !== null && (
          <g>
            <line x1={x(hover)} x2={x(hover)} y1={T} y2={H - B} className="crosshair" />
            <circle cx={x(hover)} cy={y(values[hover])} r="5" fill="var(--series)" stroke="var(--card)" strokeWidth="2" />
          </g>
        )}
      </svg>
      {hover !== null && (
        <div className="tooltip" style={{ left: `${(x(hover) / W) * 100}%` }}>
          <div className="muted small">{MONTH.format(new Date(months[hover]))}</div>
          <strong>{money(values[hover])} {currency}</strong>
        </div>
      )}
    </div>
  );
}

// Month labels about 70px apart; the last month is always labelled, and the
// regular label before it is dropped if it would sit too close.
function labelAt(i: number, n: number, width: number): boolean {
  const step = Math.max(1, Math.ceil(n / Math.max(2, Math.floor(width / 70))));
  if (i === n - 1) return true;
  return i % step === 0 && n - 1 - i >= step * 0.75;
}

function niceMax(v: number): number {
  const p = 10 ** Math.floor(Math.log10(v));
  for (const m of [1, 1.5, 2, 2.5, 3, 4, 5, 6, 8, 10]) if (m * p >= v) return m * p;
  return 10 * p;
}
