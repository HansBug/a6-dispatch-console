import { attr, finite, records } from './presentation.ts'

type Point = { at: number; row: Record<string, unknown> }
export function historyPoints(history: unknown): Point[] {
  const selected = new Map<number, Point>()
  for (const row of records(history)) {
    const stamp = row.market_asof
    const at =
      finite(stamp) && stamp > 0
        ? stamp < 1e11
          ? stamp * 1000
          : stamp
        : typeof stamp === 'string'
          ? Date.parse(stamp)
          : NaN
    // Failed refreshes retain a previous market timestamp and do not create another sample.
    if (
      !Number.isFinite(at) ||
      !['fresh', 'ok', 'unlisted'].includes(String(row.market_status)) ||
      row.latest_collection === 'failed' ||
      !row.summary ||
      selected.has(at)
    )
      continue
    selected.set(at, { at, row })
  }
  return [...selected.values()].sort((a, b) => a.at - b.at)
}
export const historyMetrics = [
  { key: 'min_input_usd_per_m', label: '输入起价', unit: 'USD / 百万 token', color: '#6754b7' },
  { key: 'median_ttft_ms', label: '首字 P50', unit: '秒', color: '#366da4' },
  { key: 'median_success_24h', label: '24h 成功率', unit: '%', color: '#167d73' },
  { key: 'median_cache_index', label: '缓存指标', unit: '%', color: '#ad6a26' },
] as const
export type HistoryMetric = (typeof historyMetrics)[number]['key']
export function historicValue(row: Record<string, unknown>, key: HistoryMetric) {
  const n = attr(row.summary, key)
  if (!finite(n) || n < 0) return null
  if (key === 'median_ttft_ms') return n > 0 ? n / 1000 : null
  if (key === 'median_success_24h' || key === 'median_cache_index') return n <= 1 ? n * 100 : null
  return n
}
export function vendorModelUrl(value: unknown): string | null {
  if (typeof value !== 'string') return null
  try {
    const u = new URL(value)
    if (
      u.protocol === 'https:' &&
      !u.port &&
      !u.username &&
      !u.password &&
      ['developers.openai.com', 'platform.openai.com', 'platform.claude.com', 'docs.anthropic.com'].includes(
        u.hostname,
      )
    )
      return u.href
  } catch {}
  return null
}

export function historicSeries(history: unknown, points: Point[], key: HistoryMetric, interval: unknown) {
  const series = points.map((p) => [p.at, historicValue(p.row, key)])
  if (points.length < 2) return series
  const earliest = points[0].at,
    latest = points[points.length - 1].at
  const marks = new Set(points.map((p) => p.at)),
    gaps = new Set<number>()
  for (const row of records(history)) {
    if (
      !['stale', 'source_unavailable', 'pending'].includes(String(row.market_status)) &&
      row.latest_collection !== 'failed'
    )
      continue
    const at = typeof row.ts === 'string' ? Date.parse(row.ts) : NaN
    if (at > earliest && at < latest && !marks.has(at)) gaps.add(at)
  }
  if (finite(interval) && interval > 0) {
    for (let i = 1; i < points.length; i++) {
      const before = points[i - 1].at,
        after = points[i].at
      if (after - before > 2.5 * interval * 1000) gaps.add(Math.round((before + after) / 2))
    }
  }
  return [...series, ...[...gaps].map((t) => [t, null])].sort((a, b) => (a[0] ?? 0) - (b[0] ?? 0))
}
