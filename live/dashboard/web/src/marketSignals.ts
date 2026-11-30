import { workspace } from './instance.ts'
import type { Listing, Merchant } from './schema.ts'
import { fraction, numberText, officialUrl, seconds, usd } from './presentation.ts'

export type Axis = 'input' | 'output' | 'latency' | 'availability' | 'cache' | 'modeled' | 'settled'
export type Range = [number, number]
export interface Viewport {
  x: Range
  y: Range
}
type RecordData = Record<string, unknown>
export interface AvailabilityWindow {
  k: number
  n: number
  complete: boolean
  start?: string | number
  end?: string | number
}
export type MarketListing = Listing & {
  recent_window?: AvailabilityWindow
  modeled_usd?: number | null
  settled_usd?: number | null
  settled_count?: number | null
  planning_ttft_ms?: number | null
  objective_per_delivery?: number | null
  modeled_cached_input_fraction?: number | null
  cost_without_market_cache_prior_usd?: number | null
}
export interface Dot {
  x: number
  y: number
  rows: MarketListing[]
}
export const AXES: Record<
  Axis,
  { label: string; unit: string; short: string; step: number; ceiling?: number }
> = {
  input: { label: '输入报价', unit: 'USD / 百万 token', short: '输入价', step: 0.001 },
  output: { label: '输出报价', unit: 'USD / 百万 token', short: '输出价', step: 0.001 },
  latency: { label: '首字 P50', unit: '秒', short: '首字', step: 0.01 },
  availability: { label: '最近完整 4h 可用率', unit: '%', short: '4h 可用率', step: 0.1, ceiling: 100 },
  cache: { label: '24h 市场缓存指标', unit: '%', short: '市场缓存', step: 0.1, ceiling: 100 },
  modeled: { label: '标准请求估算采购费', unit: 'USD / 次', short: '估算采购费', step: 0.000001 },
  settled: { label: '本地已核单均实付', unit: 'USD / 笔', short: '已核实付', step: 0.000001 },
}

const record = (v: unknown): RecordData =>
  v !== null && typeof v === 'object' && !Array.isArray(v) ? (v as RecordData) : {}
const num = (v: unknown) => (typeof v === 'number' && Number.isFinite(v) && v >= 0 ? v : null)
const positiveId = (v: unknown) => (typeof v === 'number' && Number.isSafeInteger(v) && v > 0 ? v : null)
const text = (v: unknown) => (typeof v === 'string' && v.length > 0 ? v : null)
const rate = (v: unknown) => {
  const a = num(v)
  return a !== null && a <= 1 ? a : null
}
const moment = (v: unknown) => (typeof v === 'string' || typeof v === 'number' ? v : undefined)
export function listingKey(r: { supplier_id: number; channel_id: number; listing_id: number }) {
  return `${r.supplier_id}/${r.channel_id}/${r.listing_id}`
}

/** The 4-hour blocks are chronological. A partial bucket, 0/0 and an unknown denominator stay distinct. */
function latestWindow(value: unknown, ranges: unknown): AvailabilityWindow | undefined {
  if (!Array.isArray(value) || value.length !== 3) return
  const w = record(value[2]),
    range = record(Array.isArray(ranges) ? ranges[2] : undefined)
  const k = num(w.k),
    n = num(w.n)
  if (k === null || n === null || !Number.isSafeInteger(k) || !Number.isSafeInteger(n) || k > n) return
  return {
    k,
    n,
    complete: w.complete === true,
    start: moment(w.start ?? range.start),
    end: moment(w.end ?? range.end),
  }
}

export function normalizeListing(
  value: unknown,
  model: string,
  ranges?: unknown,
  binding?: Listing,
  merchant?: Merchant,
): MarketListing | null {
  const r = record(value),
    supplier_id = positiveId(r.supplier_id),
    channel_id = positiveId(r.channel_id),
    listing_id = positiveId(r.listing_id)
  if (!supplier_id || !channel_id || !listing_id || (r.model != null && r.model !== model)) return null
  const measured = record(r.prices),
    micro = record(r.price_micros)
  const currency = text(r.pricing_currency),
    unit = text(r.pricing_unit),
    cacheState = text(r.cache_state ?? r.cache_hit_state)
  const price = (key: string) => {
    if (currency !== 'USD' || (key !== 'per_request' && unit !== 'per_1m_tokens')) return null
    const native = num(measured[key]),
      quoted = num(micro[key + '_price_micros'])
    return native ?? (quoted !== null ? quoted / 1e6 : null)
  }
  const bound =
    binding && listingKey(binding) === listingKey({ supplier_id, channel_id, listing_id })
      ? positiveId(binding.account_id)
      : null
  const account_id = positiveId(r.account_id) ?? bound
  const correctLedger =
    merchant &&
    account_id === merchant.account_id &&
    supplier_id === merchant.supplier_id &&
    channel_id === merchant.channel_id &&
    (merchant.listing_id == null || merchant.listing_id === listing_id)
  const count = correctLedger ? num(merchant.settled_receipts) : null,
    paid = correctLedger ? num(merchant.spend_usd) : null
  const cache = cacheState === 'zero' ? 0 : cacheState === 'rate' ? rate(r.cache_index) : null
  const excluded = Array.isArray(r.exclusions)
    ? r.exclusions.filter((v): v is string => typeof v === 'string')
    : null
  const cash =
    currency === 'USD' && !excluded?.includes('unsupported_price')
      ? num(r.quote_cost_per_attempt_usd ?? r.cost_per_attempt)
      : null
  const probability = rate(r.market_mean ?? r.p_success),
    objective = num(r.objective_per_attempt)
  const rawWindows = Array.isArray(r.windows) ? r.windows : null
  const windowSamples = rawWindows?.map((w) => {
    const s = record(w)
    return {
      k: num(s.k),
      n: num(s.n),
      rate: rate(s.rate),
      wilson: rate(s.wilson),
      complete: typeof s.complete === 'boolean' ? s.complete : null,
    }
  })
  const listingUrl = workspace.market_origin ? new URL('/api/marketplace/public/channels/search', workspace.market_origin) : null
  if (listingUrl) {
    listingUrl.search = new URLSearchParams({model, supplier_id: String(supplier_id), page: '1',
      page_size: '100', exclude_unavailable: 'false'}).toString()
  }
  const sellerUrl = listingUrl?.href
  listingUrl?.searchParams.set('channel_id', String(channel_id))
  const last = r.last_success_at
  return {
    supplier_id,
    channel_id,
    listing_id,
    account_id,
    supplier_name: text(r.supplier_name),
    channel_name: text(r.channel_name),
    merchant_url: officialUrl(r.merchant_url) ?? sellerUrl,
    listing_url: officialUrl(r.listing_url) ?? listingUrl?.href,
    pricing_currency: currency,
    pricing_unit: unit,
    charge_type: text(r.charge_type),
    available: typeof r.available === 'boolean' ? r.available : null,
    badge: text(r.badge),
    bond_usd: num(r.bond_usd),
    p50_ttft_ms: num(r.p50_ttft_ms) || null,
    throughput_tps: num(r.throughput_tps),
    cache_state: cacheState,
    cache_index: cache,
    cache_constraint_index: rate(r.cache_constraint_index),
    prices: {
      input: price('input'),
      output: price('output'),
      cache_read: price('cache_read'),
      cache_write: price('cache_write'),
      per_request: price('per_request'),
    },
    success_rate_24h: rate(r.success_rate_24h),
    success_rate_7d: rate(r.success_rate_7d),
    windows: windowSamples,
    recent_window: latestWindow(rawWindows, ranges),
    exclusions: excluded,
    last_success_at:
      typeof last === 'string'
        ? last
        : typeof last === 'number' && last > 0 && last < 1e11
          ? new Date(last * 1000).toISOString()
          : null,
    modeled_usd: cash,
    quote_cost_per_attempt_usd: cash,
    modeled_capacity_per_hour: num(r.modeled_capacity_per_hour ?? r.capacity_per_hour),
    market_mean: probability,
    planning_ttft_ms: num(r.planning_ttft_ms),
    objective_per_delivery:
      cash === null
        ? null
        : (num(r.objective_per_expected_delivery) ??
          (probability && objective !== null ? objective / probability : null)),
    modeled_cached_input_fraction: rate(r.modeled_cached_input_fraction ?? r.input_token_read_fraction),
    cost_without_market_cache_prior_usd: cash === null ? null : num(r.cost_without_market_cache_prior_usd),
    settled_count: count,
    settled_usd: count && paid !== null && merchant?.spend_complete === true ? paid / count : null,
  }
}

export const recentSample = (row: MarketListing) => row.recent_window
export function axisValue(r: MarketListing, axis: Axis): number | null {
  switch (axis) {
    case 'input':
    case 'output':
      return num(r.prices?.[axis])
    case 'latency':
      return r.p50_ttft_ms && r.p50_ttft_ms > 0 ? r.p50_ttft_ms / 1000 : null
    case 'cache':
      return r.cache_index == null ? null : r.cache_index * 100
    case 'availability': {
      const w = recentSample(r)
      return w?.complete && w.n > 0 ? (100 * w.k) / w.n : null
    }
    case 'modeled':
      return num(r.modeled_usd)
    case 'settled':
      return num(r.settled_usd)
  }
}
export function formatSignal(n: number | null | undefined, axis: Axis) {
  if (n == null) return '—'
  if (axis === 'latency') return seconds(n * 1000)
  if (axis === 'availability' || axis === 'cache') return fraction(n / 100, 2)
  return usd(n, axis === 'input' || axis === 'output' ? 5 : 7)
}
export function quantile(sorted: number[], q: number): number {
  const i = (sorted.length - 1) * q,
    lo = Math.floor(i)
  return sorted[lo] + (sorted[Math.ceil(i)] - sorted[lo]) * (i - lo)
}

function padded(lo: number, hi: number, axis: Axis): Range {
  const { step, ceiling } = AXES[axis]
  const pad = Math.max(step, (hi - lo) * 0.07, hi === lo ? hi * 0.025 : 0)
  return [Math.max(0, lo - pad), Math.min(ceiling ?? Infinity, hi + pad)]
}

function narrowest(sorted: number[], count: number): number[] {
  let start = 0
  for (let i = 1; i <= sorted.length - count; i++) {
    if (sorted[i + count - 1] - sorted[i] < sorted[start + count - 1] - sorted[start]) start = i
  }
  return sorted.slice(start, start + count)
}

/** Tukey fences use actual observed inliers. A separated minority mode can pull both quartiles apart. */
export function axisRanges(values: number[], axis: Axis): { core: Range; full: Range } | null {
  const cap = AXES[axis].ceiling ?? Infinity
  const sorted = values.filter((v) => Number.isFinite(v) && v >= 0 && v <= cap).sort((a, b) => a - b)
  if (!sorted.length) return null
  const full = padded(sorted[0], sorted.at(-1)!, axis)
  if (sorted.length < 4) return { core: full, full }
  const q1 = quantile(sorted, 0.25),
    q3 = quantile(sorted, 0.75),
    iqr = q3 - q1
  let core = sorted.filter((v) => v >= q1 - 1.5 * iqr && v <= q3 + 1.5 * iqr)
  const count = Math.ceil(sorted.length * 0.75)
  if (core.length < count) core = narrowest(sorted, count)
  if (sorted.length >= 8) {
    const dense = narrowest(sorted, Math.ceil((sorted.length * 2) / 3))
    const lo = dense[0],
      hi = dense.at(-1)!,
      size = Math.max(hi - lo, AXES[axis].step)
    const neighbors = sorted.filter((v) => v < lo || v > hi)
    // Reserve this tighter view for a clearly separate mode. Balanced modes and continuous tails stay intact.
    if (
      neighbors.length &&
      Math.min(...neighbors.map((v) => (v < lo ? lo - v : v - hi))) >= 4 * size &&
      core.at(-1)! - core[0] >= 12 * size
    )
      core = dense
  }
  return { full, core: padded(core[0], core.at(-1)!, axis) }
}

export function clampRange(range: Range, full: Range): Range {
  const width = Math.min(range[1] - range[0], full[1] - full[0])
  if (!Number.isFinite(width) || width <= 0) return [...full]
  const start = Math.min(Math.max(range[0], full[0]), full[1] - width)
  return [start, Math.min(full[1], start + width)]
}

export function chartPoints(rows: MarketListing[], xAxis: Axis, yAxis: Axis) {
  const groups = new Map<string, Dot>(),
    xs: number[] = [],
    ys: number[] = []
  const missing = { x: 0, y: 0, both: 0 }
  for (const row of rows) {
    const x = axisValue(row, xAxis),
      y = axisValue(row, yAxis)
    if (x === null || y === null) {
      missing[x === null && y === null ? 'both' : x === null ? 'x' : 'y']++
      continue
    }
    xs.push(x)
    ys.push(y)
    const key = JSON.stringify([x, y]),
      group = groups.get(key)
    if (group) group.rows.push(row)
    else groups.set(key, { x, y, rows: [row] })
  }
  const x = axisRanges(xs, xAxis),
    y = axisRanges(ys, yAxis)
  const empty: Range = [0, 1]
  return {
    points: [...groups.values()],
    total: xs.length,
    missing,
    core: { x: x?.core ?? empty, y: y?.core ?? empty },
    full: { x: x?.full ?? empty, y: y?.full ?? empty },
  }
}
export const insideCount = (points: Dot[], v: Viewport) =>
  points.reduce(
    (n, p) => n + (p.x >= v.x[0] && p.x <= v.x[1] && p.y >= v.y[0] && p.y <= v.y[1] ? p.rows.length : 0),
    0,
  )

export function distribution(rows: MarketListing[], axis: Axis) {
  const values = rows
    .map((r) => axisValue(r, axis))
    .filter((v): v is number => v !== null)
    .sort((a, b) => a - b)
  if (!values.length) return { count: 0, median: null, bins: [] }
  const range = axisRanges(values, axis)!.full,
    bins = new Array<number>(12).fill(0)
  for (const v of values) {
    const bin = Math.max(
      0,
      Math.min(bins.length - 1, Math.floor(((v - range[0]) / (range[1] - range[0])) * bins.length)),
    )
    bins[bin]++
  }
  return { count: values.length, median: quantile(values, 0.5), bins }
}

export function windowLabel(row: MarketListing) {
  const w = recentSample(row)
  if (!w) return '样本未披露'
  if (!w.complete) return '采样窗口不完整'
  if (w.n === 0) return '0 / 0 · 无调用'
  return `${numberText(w.k)} / ${numberText(w.n)} · ${formatSignal((100 * w.k) / w.n, 'availability')}`
}
