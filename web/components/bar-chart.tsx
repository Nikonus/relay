export type Segment = { key: "success" | "error" | "rejected"; label: string; value: number };
export type Bar = { label: string; segments: Segment[] };

const W = 640;
const H = 220;
const M = { top: 12, right: 12, bottom: 28, left: 44 };

function niceMax(n: number): number {
  if (n <= 5) return 5;
  const pow = 10 ** Math.floor(Math.log10(n));
  return Math.ceil(n / pow) * pow;
}

/** Stacked bars. Every chart states its unit and time range; empty data renders a message, not an empty frame. */
export function BarChart({ title, unit, range, bars }: { title: string; unit: string; range: string; bars: Bar[] }) {
  const total = bars.reduce((s, b) => s + b.segments.reduce((x, y) => x + y.value, 0), 0);
  if (bars.length === 0 || total === 0) {
    return <p className="empty">No requests in this range ({range}).</p>;
  }
  const max = niceMax(Math.max(...bars.map((b) => b.segments.reduce((s, x) => s + x.value, 0))));
  const plotW = W - M.left - M.right;
  const plotH = H - M.top - M.bottom;
  const step = plotW / bars.length;
  const barW = Math.max(2, Math.min(36, step * 0.7));
  const labelEvery = Math.ceil(bars.length / 8);

  return (
    <figure style={{ margin: 0 }}>
      <svg className="chart" viewBox={`0 0 ${W} ${H}`} role="img" aria-label={`${title}. ${unit}. ${range}.`}>
        {[0, 0.5, 1].map((t) => {
          const y = M.top + plotH - plotH * t;
          return (
            <g key={t}>
              <line className="grid" x1={M.left} x2={W - M.right} y1={y} y2={y} />
              <text x={M.left - 6} y={y + 4} textAnchor="end">
                {Math.round(max * t)}
              </text>
            </g>
          );
        })}
        <line className="axis" x1={M.left} x2={W - M.right} y1={M.top + plotH} y2={M.top + plotH} />
        {bars.map((bar, i) => {
          const x = M.left + step * i + (step - barW) / 2;
          let y = M.top + plotH;
          return (
            <g key={bar.label}>
              {bar.segments.map((seg) => {
                const h = (seg.value / max) * plotH;
                y -= h;
                return h > 0 ? (
                  <rect key={seg.key} className={`seg-${seg.key}`} x={x} y={y} width={barW} height={h}>
                    <title>{`${bar.label}: ${seg.label} ${seg.value}`}</title>
                  </rect>
                ) : null;
              })}
              {i % labelEvery === 0 ? (
                <text x={x + barW / 2} y={H - 8} textAnchor="middle">
                  {bar.label}
                </text>
              ) : null}
            </g>
          );
        })}
      </svg>
      <figcaption className="legend">
        <span>
          <i className="seg-success" />
          Success
        </span>
        <span>
          <i className="seg-error" />
          Error
        </span>
        <span>
          <i className="seg-rejected" />
          Rejected
        </span>
        <span>
          {unit}, {range}
        </span>
      </figcaption>
    </figure>
  );
}
