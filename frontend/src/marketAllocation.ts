import { currentPlan, type ModelAllocation } from './planSchema'
import type { Dot, MarketListing } from './marketSignals.ts'
import { listingKey } from './marketSignals.ts'

export const SCATTER_OPACITY = 0.62
export type Sizing = 'target' | 'new' | 'count' | 'spend'
type Status = 'primary' | 'standby' | 'draining' | 'excluded' | 'unknown'
type Obj = Record<string, unknown>
type Identity = { supplier_id: number; channel_id: number; listing_id: number }
export type Allocation = Identity & {
  share: number | null
  newCount: number | null
  count: number | null
  spend: number | null
  status: Status
  depleted?: boolean
}
export type AllocationSnapshot = {
  kind: 'native' | 'market' | 'unknown'
  basis: 'native' | 'market' | 'forecast'
  targetAvailable: boolean
  targetReason: string
  entries: Map<string, Allocation>
  newTotal: number | null
  countTotal: number | null
  spendTotal: number | null
  partial: boolean
  hours: number | null
  windowStart: string | null
  windowEnd: string | null
  expiryMs: number | null
}
const record = (v: unknown): Obj =>
  v !== null && typeof v === 'object' && !Array.isArray(v) ? (v as Obj) : {}
const rows = (v: unknown) => (Array.isArray(v) ? v.map(record) : [])
const positive = (v: unknown) => (typeof v === 'number' && Number.isSafeInteger(v) && v > 0 ? v : null)
const nonnegative = (v: unknown) => (typeof v === 'number' && Number.isFinite(v) && v >= 0 ? v : null)
const count = (v: unknown) => (typeof v === 'number' && Number.isSafeInteger(v) && v >= 0 ? v : null)
const date = (v: unknown) => (typeof v === 'string' && Number.isFinite(Date.parse(v)) ? Date.parse(v) : null)
const sum = (values: number[]) => values.reduce((a, b) => a + b, 0)
function identity(v: Obj): Identity | null {
  const supplier_id = positive(v.supplier_id),
    channel_id = positive(v.channel_id),
    listing_id = positive(v.listing_id)
  return supplier_id && channel_id && listing_id ? { supplier_id, channel_id, listing_id } : null
}
function observedWithin(v: unknown, now: number) {
  const t = date(v)
  return t !== null && t <= now + 5000
}
function nearestExpiry(now: number, ...fields: unknown[]) {
  const dates = fields.map(date)
  return dates.length && dates.every((d): d is number => d !== null && d > now) ? Math.min(...dates) : null
}
function nativeEntries(out: AllocationSnapshot, overview: Obj, decision: Obj, now: number) {
  const r = record(overview.routing),
    stats = record(overview.stats),
    members = rows(overview.merchants)
  out.hours = positive(overview.hours)
  const start = date(stats.window_start),
    end = date(stats.window_end)
  if (start !== null && end !== null && start < end) {
    out.windowStart = String(stats.window_start)
    out.windowEnd = String(stats.window_end)
  }
  const comparable = decision.revision === r.revision && typeof r.revision === 'string'
  const hints = comparable ? rows(decision.accounts) : []
  const roster = members.map((m) => {
    const hint = hints.find(
      (row) =>
        positive(m.account_id) !== null &&
        row.account_id === m.account_id &&
        row.supplier_id === m.supplier_id &&
        row.channel_id === m.channel_id &&
        (m.listing_id == null || row.listing_id === m.listing_id),
    )
    return { m, hint, ids: identity(m) ?? (m.listing_id == null && hint ? identity(hint) : null) }
  })
  const haveKeys =
    roster.length > 0 &&
    roster.every(({ m, ids }) => ids && positive(m.account_id)) &&
    new Set(roster.map(({ ids }) => ids && listingKey(ids))).size === roster.length &&
    new Set(roster.map(({ m }) => m.account_id)).size === roster.length
  const effective = record(r.effective_weights),
    deadline = r.continuity_first === true ? nearestExpiry(now, r.target_valid_until) : nearestExpiry(
      now,
      r.expires_at,
      r.health_expires_at,
      ...(r.next_health_change_at ? [r.next_health_change_at] : []),
    )
  const verified =
    r.serving === true &&
    ['serving', 'failover', 'degraded'].includes(String(r.state)) &&
    r.authority === 'native_channel' &&
    observedWithin(r.native_verified_at, now) &&
    deadline !== null &&
    haveKeys &&
    new Set(members.map((m) => m.supplier_id)).size === members.length &&
    members.every((m) => {
      const pct = nonnegative(m.effective_share)
      return (
        pct !== null &&
        pct <= 100 &&
        !(pct > 0 && ['excluded', 'halted', 'draining'].includes(String(m.selection_state))) &&
        nonnegative(effective[String(m.supplier_id)]) !== null &&
        Math.abs(pct - Number(effective[String(m.supplier_id)])) <= 1e-5
      )
    }) &&
    Math.abs(sum(members.map((m) => Number(m.effective_share))) - 100) <= 1e-4
  out.targetAvailable = verified
  if (verified) out.expiryMs = deadline
  const policyEnds = date(r.expires_at),
    healthEnds = date(r.health_expires_at)
  if (verified) out.targetReason = r.state === 'degraded' ? '原生仍在服务，冗余已降级' : '已核验当前原生路由'
  else if (r.state === 'native_mismatch') out.targetReason = '原生路由与配置回读不符'
  else if (r.state === 'expired' || (r.continuity_first !== true && policyEnds !== null && policyEnds <= now))
    out.targetReason = '原生路由策略已到期'
  else if (r.state === 'halted') out.targetReason = '原生路由暂停，当前没有新派单份额'
  else if (r.continuity_first !== true && healthEnds !== null && healthEnds <= now) out.targetReason = '原生路由健康租约已到期'
  else out.targetReason = '原生路由与健康读数尚未核验'
  const sources = record(overview.availability)
  const poll = positive(r.interval_seconds)
  const ledgerDeadline = end !== null && poll !== null ? end + (poll * 2 + 30) * 1000 : null
  const windowOK = haveKeys && out.windowEnd !== null && end !== null && end <= now + 5000 &&
    record(sources.telemetry).status !== 'stale' && (ledgerDeadline === null || now < ledgerDeadline)
  if (windowOK && ledgerDeadline !== null) out.expiryMs = Math.min(out.expiryMs ?? Infinity, ledgerDeadline)
  const ledgerOK = windowOK && record(sources.receipts).ok === true
  const newCounts = members.map((m) => count(m.native_new_attempts))
  const newTotal = count(stats.native_new_attempts)
  if (windowOK && record(sources.edge).ok === true && record(sources.native_dispatch).ok === true &&
      newTotal !== null && newCounts.every((n): n is number => n !== null) && sum(newCounts) === newTotal)
    out.newTotal = newTotal
  const counts = members.map((m) => count(m.settled_receipts)),
    spends = members.map((m) => nonnegative(m.spend_usd))
  const totalCount = count(stats.settled_receipts),
    totalSpend = nonnegative(stats.spend_usd)
  if (
    ledgerOK &&
    totalCount !== null &&
    counts.every((n): n is number => n !== null) &&
    sum(counts) === totalCount
  )
    out.countTotal = totalCount
  if (
    ledgerOK &&
    totalSpend !== null &&
    spends.every((n): n is number => n !== null) &&
    Math.abs(sum(spends) - totalSpend) <= Math.max(1e-9, totalSpend * 1e-7)
  )
    out.spendTotal = totalSpend
  out.partial =
    stats.spend_complete !== true ||
    stats.window_fully_settled === false ||
    stats.settlement_pending === true ||
    members.some((m) => m.spend_complete !== true)
  for (const { m, hint, ids } of roster) {
    if (!haveKeys || !ids) continue
    const share = verified ? Number(m.effective_share) / 100 : null
    let status: Status = 'unknown'
    if (verified) {
      if (share !== null && share > 0) status = 'primary'
      else if (m.selection_state === 'draining') status = 'draining'
      else if (
        m.selection_state === 'excluded' ||
        m.selection_state === 'halted' ||
        (m.selection_state == null && hint?.role === 'excluded')
      )
        status = 'excluded'
      else if (
        (m.selection_state === 'selected' || (m.selection_state == null && hint?.role === 'standby')) &&
        (r.continuity_first === true || Object.values(record(r.failovers)).some(
          (v) => (nonnegative(record(v)[String(m.supplier_id)]) ?? 0) > 0,
        ))
      )
        status = 'standby'
    }
    out.entries.set(listingKey(ids), {
      ...ids,
      status,
      share,
      depleted: record(m.a6_quota).unlimited_quota !== true && record(m.a6_quota).remaining_units !== null &&
        typeof record(m.a6_quota).remaining_units === 'number' && Number(record(m.a6_quota).remaining_units) <= 0,
      newCount: out.newTotal !== null ? count(m.native_new_attempts) : null,
      count: out.countTotal !== null ? count(m.settled_receipts) : null,
      spend: out.spendTotal !== null ? nonnegative(m.spend_usd) : null,
    })
  }
}
function publicEntries(out: AllocationSnapshot, market: Obj, now: number) {
  if (
    market.watch_enabled === false ||
    market.schedule_status === 'paused' ||
    market.schedule_status === 'archived'
  ) {
    out.targetReason = '市场采样已暂停，当前没有预计份额'
    return
  }
  const analysis = record(market.analysis),
    choices = rows(analysis.accounts),
    deadline = nearestExpiry(now, market.expires_at)
  const fresh =
    ['fresh', 'stale'].includes(String(market.market_status)) &&
    (market.data_freshness == null || market.data_freshness === 'fresh') &&
    observedWithin(market.observed_at, now) &&
    deadline !== null
  const feasible = analysis.feasible === true
  const ids = choices.map(identity),
    shares = choices.map((c) => nonnegative(c.share))
  const valid =
    fresh &&
    feasible &&
    (!analysis.model || analysis.model === market.model) &&
    choices.length > 0 &&
    ids.every((i): i is Identity => i !== null) &&
    new Set(ids.map((i) => i && listingKey(i))).size === ids.length &&
    choices.every(
      (r, i) =>
        (r.model == null || r.model === market.model) &&
        ((r.role === 'primary' && shares[i] !== null && shares[i]! > 0) ||
          (r.role === 'standby' && shares[i] === 0)),
    ) &&
    shares.every((s): s is number => s !== null && s <= 1) &&
    Math.abs(sum(shares) - 1) < 1e-6
  out.targetReason = !fresh
    ? '公开方案尚无有效快照'
    : !feasible
      ? '当前公开方案不可行，暂无预计份额'
      : !valid
        ? '公开份额尚未核验'
        : '公开行情采购估算'
  if (!valid) return
  out.targetAvailable = true
  out.expiryMs = deadline
  choices.forEach((r, i) => {
    const binding = ids[i]!
    out.entries.set(listingKey(binding), {
      ...binding,
      status: r.role === 'primary' ? 'primary' : 'standby',
      share: shares[i],
      newCount: null,
      count: null,
      spend: null,
    })
  })
}
export function allocationSnapshot(
  model: string,
  native: unknown,
  publicAnalysis: unknown,
  insights: unknown,
  now = Date.now(),
  modelPlan?: ModelAllocation,
): AllocationSnapshot {
  const o = record(native),
    m = record(publicAnalysis),
    i = record(insights)
  const actual = o.model === model && model !== '',
    publication = m.model === model && model !== ''
  const kind = actual ? 'native' : publication ? 'market' : 'unknown'
  const out: AllocationSnapshot = {
    kind,
    basis: actual ? 'native' : 'market',
    entries: new Map(),
    targetAvailable: false,
    targetReason: '尚无可核验的分配方案',
    newTotal: null,
    countTotal: null,
    spendTotal: null,
    partial: true,
    hours: null,
    windowStart: null,
    windowEnd: null,
    expiryMs: null,
  }
  if (actual) nativeEntries(out, o, i.model === model ? record(i.decision) : {}, now)
  else if (publication) publicEntries(out, m, now)
  if (modelPlan?.model === model) {
    const run = currentPlan(modelPlan)
    out.basis = 'forecast'
    out.targetAvailable = !!run?.plan
    out.targetReason = run?.plan ? '按最新采购方案的商户比例显示' : '当前没有可行的预计采购方案'
    for (const entry of out.entries.values()) {
      entry.share = null
      entry.status = 'unknown'
    }
    for (const row of run?.plan?.accounts ?? []) {
      const key = listingKey(row)
      const previous = out.entries.get(key)
      out.entries.set(key, {
        supplier_id: row.supplier_id, channel_id: row.channel_id, listing_id: row.listing_id,
        newCount: previous?.newCount ?? null, count: previous?.count ?? null, spend: previous?.spend ?? null,
        depleted: previous?.depleted, share: row.share, status: row.share > 0 ? 'primary' : row.role === 'standby' ? 'standby' : 'excluded',
      })
    }
  }
  return out
}
export function volumeFraction(entry: Allocation | undefined, mode: Sizing, s: AllocationSnapshot) {
  if (!entry) return null
  if (mode === 'target') return entry.share
  if (mode === 'new') return s.newTotal && entry.newCount !== null ? entry.newCount / s.newTotal : null
  const amount = mode === 'count' ? entry.count : entry.spend,
    total = mode === 'count' ? s.countTotal : s.spendTotal
  return total === null || amount === null ? null : total === 0 ? 0 : amount / total
}
/** Positive circle areas encode the purchase measure linearly. */
export const areaDiameter = (fraction: number | null) =>
  fraction !== null && fraction > 0 ? 64 * Math.sqrt(Math.min(1, fraction)) : 0
export function unallocatedDiameter(snapshot: AllocationSnapshot, mode: Sizing) {
  let diameter = 6
  for (const entry of snapshot.entries.values()) {
    const positive = areaDiameter(volumeFraction(entry, mode, snapshot))
    if (positive > 0) diameter = Math.min(diameter, positive / 2)
  }
  return diameter
}
export type PlotMark = {
  row: MarketListing
  dot: Dot
  entry?: Allocation
  fraction: number | null
  diameter: number
  dx: number
  dy: number
}
export function markLayout(dots: Dot[], snapshot: AllocationSnapshot, mode: Sizing): PlotMark[] {
  const result: PlotMark[] = [],
    zero = unallocatedDiameter(snapshot, mode)
  for (const dot of dots) {
    const members = [...dot.rows].sort(
      (a, b) => a.supplier_id - b.supplier_id || a.channel_id - b.channel_id || a.listing_id - b.listing_id,
    )
    const marks = members.map((row) => {
      const entry = snapshot.entries.get(listingKey(row)),
        fraction = volumeFraction(entry, mode, snapshot)
      return {
        row,
        dot,
        entry,
        fraction,
        diameter: areaDiameter(fraction) || zero,
        dx: 0,
        dy: 0,
      }
    })
    result.push(...marks)
  }
  return result
}
