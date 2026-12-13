import { describe, expect, it } from "vitest";
import { formatDateTime, formatInt, formatMicros, formatMs, formatPct, parseCsv, rangeToQuery } from "@/lib/format";

describe("format", () => {
  it("handles missing values explicitly", () => {
    for (const f of [formatInt, formatPct, formatMs, formatMicros]) expect(f(null)).toBe("n/a");
  });
  it("formats numbers", () => {
    expect(formatInt(1234567)).toBe("1,234,567");
    expect(formatPct(0.12345)).toBe("12.3%");
    expect(formatMs(4.25)).toBe("4.3 ms");
    expect(formatMs(120)).toBe("120 ms");
    expect(formatMs(2500)).toBe("2.50 s");
  });
  it("formats micro-USD with enough precision for small estimates", () => {
    expect(formatMicros(0)).toBe("$0.0000");
    expect(formatMicros(8)).toBe("$0.000008");
    expect(formatMicros(1_500_000)).toBe("$1.5000");
  });
  it("formats dates in UTC and tolerates bad input", () => {
    expect(formatDateTime("2026-12-08T10:11:12.345Z")).toBe("2026-12-08 10:11:12 UTC");
    expect(formatDateTime(null)).toBe("never");
    expect(formatDateTime("nonsense")).toBe("invalid date");
  });
  it("builds ranges and parses csv", () => {
    const { from, to } = rangeToQuery(24, new Date("2026-12-08T00:00:00Z"));
    expect([from, to]).toEqual(["2026-12-07T00:00:00.000Z", "2026-12-08T00:00:00.000Z"]);
    expect(parseCsv(" a, b ,,c ")).toEqual(["a", "b", "c"]);
  });
});
