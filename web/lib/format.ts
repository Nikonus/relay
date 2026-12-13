export function formatInt(n: number | null | undefined): string {
  return n === null || n === undefined ? "n/a" : new Intl.NumberFormat("en-US").format(n);
}

export function formatPct(rate: number | null | undefined): string {
  return rate === null || rate === undefined ? "n/a" : `${(rate * 100).toFixed(1)}%`;
}

export function formatMs(ms: number | null | undefined): string {
  if (ms === null || ms === undefined) return "n/a";
  return ms >= 1000 ? `${(ms / 1000).toFixed(2)} s` : `${ms.toFixed(ms < 10 ? 1 : 0)} ms`;
}

/** micro-USD to a dollar string, always labelled as an estimate by callers. */
export function formatMicros(micros: number | null | undefined): string {
  if (micros === null || micros === undefined) return "n/a";
  const dollars = micros / 1_000_000;
  return `$${dollars.toFixed(dollars < 0.01 && dollars > 0 ? 6 : 4)}`;
}

export function formatDateTime(iso: string | null | undefined): string {
  if (!iso) return "never";
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? "invalid date" : d.toISOString().replace("T", " ").slice(0, 19) + " UTC";
}

export function rangeToQuery(hours: number, now: Date = new Date()): { from: string; to: string } {
  return { from: new Date(now.getTime() - hours * 3_600_000).toISOString(), to: now.toISOString() };
}

export function parseCsv(value: string): string[] {
  return value.split(",").map((s) => s.trim()).filter(Boolean);
}
