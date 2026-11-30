import { test } from 'vitest'
import assert from 'node:assert/strict'
import { allocationSnapshot, areaDiameter, markLayout, volumeFraction } from '../src/marketAllocation.ts'
import { allocationSchema } from '../src/planSchema'
import { normalizeListing, chartPoints } from '../src/marketSignals.ts'

const now = Date.parse('2026-01-01T12:00:00Z'),
  ts = (delta: number) => new Date(now + delta).toISOString()
const ids = (sid: number, lid = sid + 100) => ({ supplier_id: sid, channel_id: 50 + sid, listing_id: lid })
const merchants = [1, 2, 3].map((s, i) => ({
  ...ids(s),
  account_id: s,
  selection_state: i < 2 ? 'selected' : 'excluded',
  role: i === 0 ? 'primary' : 'standby',
  effective_share: i === 0 ? 100 : 0,
  settled_receipts: i + 1,
  spend_usd: (i + 1) / 100,
  spend_complete: true,
}))
const route = {
  authority: 'native_channel',
  state: 'serving',
  serving: true,
  revision: 'r',
  native_verified_at: ts(-10),
  expires_at: ts(100),
  health_expires_at: ts(50),
  failovers: { 1: { 2: 100 } },
  effective_weights: { 1: 100, 2: 0, 3: 0 },
}
const native = {
  model: 'm',
  hours: 6,
  routing: route,
  merchants,
  stats: {
    spend_usd: 0.06,
    settled_receipts: 6,
    spend_complete: false,
    window_start: ts(-21600000),
    window_end: ts(-1),
  },
  availability: { receipts: { ok: true } },
}
const watch = {
  model: 'm',
  mode: 'watch_only',
  market_status: 'fresh',
  expires_at: ts(1000),
  observed_at: ts(-1000),
  analysis: {
    feasible: true,
    accounts: [
      { ...ids(1, 199), role: 'primary', share: 0.25 },
      { ...ids(2), role: 'primary', share: 0.75 },
      { ...ids(3), role: 'standby', share: 0 },
    ],
    failovers: { 2: { weights: { 3: 0.75, 1: 0.25 } } },
  },
}
test('exact native tuples use current effective weights and independently reconcile window receipts and cost', () => {
  const a = allocationSnapshot('m', native, watch, null, now)
  assert.equal(a.kind, 'native')
  assert.equal(a.targetAvailable, true)
  assert.equal(a.countTotal, 6)
  assert.equal(a.spendTotal, 0.06)
  assert.equal(a.partial, true)
  assert.equal(a.entries.get('1/51/101')?.share, 1)
  assert.equal(a.entries.get('1/51/199'), undefined)
  assert.equal(a.entries.get('2/52/102')?.status, 'standby')
  assert.equal(a.entries.get('3/53/103')?.status, 'excluded')
  assert.equal(volumeFraction(a.entries.get('3/53/103'), 'count', a), 0.5)
  assert.equal(volumeFraction(a.entries.get('3/53/103'), 'spend', a), 0.5)
  assert.equal(volumeFraction(a.entries.get('3/53/103'), 'target', a), 0)
})
test('expired, stopped, mismatched and malformed plans do not inherit hypothetical allocation', () => {
  for (const r of [
    { ...route, health_expires_at: ts(-1) },
    { ...route, serving: false, state: 'halted' },
    { ...route, effective_weights: { 1: 50, 2: 0, 3: 0 } },
    { ...route, native_verified_at: null },
  ]) {
    const s = allocationSnapshot('m', { ...native, routing: r }, watch, null, now)
    assert.equal(s.targetAvailable, false)
    assert.equal(s.entries.get('1/51/101')?.share, null)
    assert.equal(s.countTotal, 6)
  }
  assert.equal(allocationSnapshot('m', null, { ...watch, mode: 'active' }, null, now).targetAvailable, true)
  assert.equal(allocationSnapshot('other', native, watch, null, now).targetAvailable, false)
  const incorrect = { ...native, merchants: [...merchants, merchants[0]] }
  assert.equal(allocationSnapshot('m', incorrect, null, null, now).countTotal, null)
})
test('credible window totals preserve zero, partial, withheld dimensions and mismatches', () => {
  const a = allocationSnapshot(
    'm',
    {
      ...native,
      merchants: merchants.map((m) => ({ ...m, spend_usd: 0, settled_receipts: 0 })),
      stats: { ...native.stats, spend_usd: 0, settled_receipts: 0 },
    },
    null,
    null,
    now,
  )
  assert.equal(a.countTotal, 0)
  assert.equal(a.spendTotal, 0)
  assert.equal(volumeFraction([...a.entries.values()][0], 'count', a), 0)
  assert.equal(allocationSnapshot('m', { ...native, availability: {} }, null, null, now).countTotal, null)
  const bad = allocationSnapshot(
    'm',
    { ...native, stats: { ...native.stats, spend_usd: 50 } },
    null,
    null,
    now,
  )
  assert.equal(bad.spendTotal, null)
  assert.equal(bad.countTotal, 6)
  assert.equal(
    allocationSnapshot(
      'm',
      { ...native, merchants: merchants.map((m, i) => (i ? m : { ...m, settled_receipts: null })) },
      null,
      null,
      now,
    ).countTotal,
    null,
  )
})
test('verified feasible watch uses fractions with actuals unavailable; stale, contradictory, unscoped snapshots have no shares', () => {
  const s = allocationSnapshot('m', null, watch, null, now)
  assert.equal(s.kind, 'market')
  assert.equal(s.targetAvailable, true)
  assert.equal(s.entries.get('1/51/199')?.share, 0.25)
  assert.equal(s.entries.get('3/53/103')?.status, 'standby')
  assert.equal(s.countTotal, null)
  for (const w of [
    { ...watch, analysis: { ...watch.analysis, feasible: false } },
    { ...watch, expires_at: ts(-1) },
    { ...watch, market_status: 'pending' },
    { ...watch, watch_enabled: false },
    { ...watch, schedule_status: 'paused' },
    {
      ...watch,
      analysis: {
        feasible: true,
        accounts: [
          { ...ids(1), share: 1 },
          { ...ids(2), share: 1 },
        ],
      },
    },
  ])
    assert.equal(allocationSnapshot('m', null, w, null, now).targetAvailable, false)
})
test('continuous first-dispatch targets survive a stale controller and stay separate from observed starts and cash', () => {
  const input = {
    ...native,
    routing: {...route, state:'degraded', continuity_first:true, expires_at:ts(-100), health_expires_at:null,
      target_valid_until:ts(5000), interval_seconds:120},
    merchants:merchants.map((m,i) => ({...m, native_new_attempts:i === 1 ? 3 : 0,
      a6_quota:{unlimited_quota:true, remaining_units:0}})),
    stats:{...native.stats,native_new_attempts:3},
    availability:{receipts:{ok:true}, native_dispatch:{ok:true}, edge:{ok:true}, telemetry:{status:'ok'}},
  }
  const a = allocationSnapshot('m', input, null, null, now)
  const reserve = a.entries.get('2/52/102')!
  assert.equal(a.targetAvailable, true)
  assert.equal(reserve.depleted, false)
  assert.equal(volumeFraction(reserve, 'target', a), 0)
  assert.equal(volumeFraction(reserve, 'new', a), 1)
  assert.notEqual(volumeFraction(reserve, 'spend', a), 1)
  const empty = allocationSnapshot('m', {...input, stats:{...input.stats, native_new_attempts:0},
    merchants:input.merchants.map(m=>({...m,native_new_attempts:0}))}, null, null, now)
  assert.equal(empty.newTotal, 0)
  assert.equal(volumeFraction(empty.entries.get('2/52/102'), 'new', empty), null)
  const stale = allocationSnapshot('m', {...input, availability:{...input.availability, telemetry:{status:'stale'}}}, null, null, now)
  assert.equal(stale.newTotal, null)
  assert.equal(stale.spendTotal, null)
  assert.equal(stale.targetAvailable, true)
  assert.equal(allocationSnapshot('m', input, null, null, now + 5100).targetAvailable, false)
})
test('purchased areas are proportional even at sub-percent weight and zero owns no area', () => {
  assert.equal(areaDiameter(0), 0)
  assert.equal(areaDiameter(null), 0)
  const area = (p: number) => Math.PI * (areaDiameter(p) / 2) ** 2
  assert.ok(Math.abs(area(0.35) / area(0.1) - 3.5) < 1e-12)
  for (const p of [0.00001, 0.001, 0.1, 0.25, 0.55, 1]) assert.ok(Math.abs(area(p) / area(1) - p) < 1e-12)
})
test('overlapping marks retain real coordinates, independent roles, stable identity and shared positions for density', () => {
  const rows = [3, 1, 2, 4, 5, 6, 7, 8, 9, 10, 11].map(
    (s) =>
      normalizeListing(
        {
          ...ids(s),
          model: 'm',
          pricing_currency: 'USD',
          pricing_unit: 'per_1m_tokens',
          prices: { input: 1 },
          p50_ttft_ms: 500,
        },
        'm',
      )!,
  )
  const make = (rs: typeof rows) =>
    markLayout(
      chartPoints(rs, 'input', 'latency').points,
      allocationSnapshot('m', native, null, null, now),
      'count',
    )
  const marks = make(rows)
  assert.equal(marks.length, rows.length)
  const order = marks.map((m) => [m.row.listing_id, m.dx, m.dy])
  assert.deepEqual(
    order,
    make([...rows].reverse()).map((m) => [m.row.listing_id, m.dx, m.dy]),
  )
  for (const m of marks) {
    assert.equal(m.dot.x, 1)
    assert.equal(m.dot.y, 0.5)
    assert.ok(m.diameter > 0)
    assert.equal(m.dx, 0)
    assert.equal(m.dy, 0)
  }
})

test('a zero allocation and an unassigned quote always use the same small circular mark', () => {
  const rows = [1, 2, 3, 9].map(
    (s) =>
      normalizeListing(
        {
          ...ids(s),
          model: 'm',
          pricing_currency: 'USD',
          pricing_unit: 'per_1m_tokens',
          prices: { input: 1 },
          p50_ttft_ms: 500,
        },
        'm',
      )!,
  )
  const marks = markLayout(
    chartPoints(rows, 'input', 'latency').points,
    allocationSnapshot('m', native, null, null, now),
    'target',
  )
  const byId = new Map(marks.map((m) => [m.row.supplier_id, m]))
  assert.equal(byId.get(2)?.entry?.status, 'standby')
  assert.equal(byId.get(3)?.entry?.status, 'excluded')
  for (const sid of [2, 3, 9]) assert.equal(byId.get(sid)?.diameter, 6)
})

test('zero remains strictly below a tiny positive purchase, including when positive quotes are filtered out', () => {
  const smaller = merchants.map((m, i) => ({ ...m, effective_share: [99.8, 0.2, 0][i] }))
  const s = allocationSnapshot(
    'm',
    { ...native, routing: { ...route, effective_weights: { 1: 99.8, 2: 0.2, 3: 0 } }, merchants: smaller },
    null,
    null,
    now,
  )
  const rows = [1, 2, 3, 9].map(
    (s) =>
      normalizeListing(
        {
          ...ids(s),
          model: 'm',
          pricing_currency: 'USD',
          pricing_unit: 'per_1m_tokens',
          prices: { input: 1 },
          p50_ttft_ms: 500,
        },
        'm',
      )!,
  )
  const measure = (r: typeof rows) =>
    markLayout(chartPoints(r, 'input', 'latency').points, s, 'target').map((m) => m.diameter)
  const all = measure(rows)
  assert.equal(all[1], areaDiameter(0.002))
  assert.equal(all[2], all[1] / 2)
  assert.equal(all[3], all[1] / 2)
  assert.deepEqual(measure(rows.slice(2)), all.slice(2))
})

test('the current per-model plan sizes forecast dots while verified ledger volumes keep their own denominator', async () => {
  const {allocation} = await import('./fixtures/allocation')
  const planned = allocation('m')
  const shares = [0.25, 0.75, 0]
  planned.latest.plan.accounts = merchants.map((m,i) => ({...m,model:'m',role:i === 2 ? 'standby':'primary',share:shares[i]}))
  const result = allocationSnapshot('m', native, watch, null, now, allocationSchema.parse(planned))
  assert.equal(result.entries.get('1/51/101')?.share,0.25)
  assert.equal(result.entries.get('2/52/102')?.share,0.75)
  assert.equal(result.spendTotal,0.06)
  assert.equal(volumeFraction(result.entries.get('3/53/103'),'count',result),0.5)
  const stale = allocationSnapshot('m', native, watch, null, now, allocationSchema.parse({...planned,status:'infeasible'}))
  assert.equal(stale.targetAvailable,false)
  assert.equal(stale.entries.get('1/51/101')?.share,null)
})
