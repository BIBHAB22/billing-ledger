// Customer avatar: initials on a colour that is stable per customer.

export function Avatar({ name, fallback, erased, size = "" }: { name?: string | null; fallback: string; erased?: boolean; size?: string }) {
  // Initials from the alphabetic words of the name ("Ada Lovelace" -> AL); with
  // only one such word, add the reference's last character so look-alike names
  // ("Customer 000123") still differ.
  const words = erased ? [] : (name ?? fallback).split(/[\s-]+/).filter((w) => /^[a-z]/i.test(w));
  const initials = erased ? "?" : words.length >= 2 ? words[0][0] + words[words.length - 1][0]
    : (words[0]?.[0] ?? "") + fallback.slice(-1);
  // A stable, well-spread hue per customer (FNV-1a hash of the reference).
  let h = 2166136261;
  for (const ch of fallback) h = Math.imul(h ^ ch.charCodeAt(0), 16777619) >>> 0;
  h ^= h >>> 13;                                   // final mix: look-alike references get far-apart hues
  h = Math.imul(h, 0x5bd1e995) >>> 0;
  h = (h ^ (h >>> 15)) % 360;
  return (
    <span className={`avatar ${size}`} aria-hidden="true"
          style={erased ? undefined : { background: `linear-gradient(135deg, hsl(${h} 70% 58%), hsl(${(h + 40) % 360} 70% 48%))`, color: "#fff" }}>
      {initials.toUpperCase() || "?"}
    </span>
  );
}
