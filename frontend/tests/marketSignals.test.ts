import assert from 'node:assert/strict'
import { test } from 'vitest'
import {
  axisRanges,
  axisValue,
  chartPoints,
  clampRange,
  insideCount,
  normalizeListing,
  recentSample,
} from '../src/marketSignals.ts'

const raw = (id: number, price: number | null, latency: number | null) => ({
  supplier_id: id,
  channel_id: id + 100,
  listing_id: id + 200,
  model: 'sample',
  pricing_currency: 'USD',
  pricing_unit: 'per_1m_tokens',
  price_micros: { input_price_micros: price == null ? null : price * 1e6 },
  p50_ttft_ms: latency,
  cache_hit_state: 'zero',
  cache_index: 0,
  windows: [
    { k: 8, n: 10, complete: true },
    { k: 11, n: 12, complete: true },
    { k: 3, n: 4, complete: true },
  ],
})
const row = (id: number, price: number | null, latency: number | null) =>
  normalizeListing(raw(id, price, latency), 'sample')!

test('dense core excludes extreme charges and retains real coordinates and multiplicities', () => {
  const rows = [1, 1, 1, 1.25, 1.7, 2, 2, 2.2, 2.1, 190000].map((price, i) => row(i + 1, price, 1000))
  const result = chartPoints(rows, 'input', 'latency')
  assert.equal(result.total, 10)
  assert.equal(result.points.length, 7)
  assert.equal(insideCount(result.points, result.core), 9)
  assert.equal(insideCount(result.points, result.full), 10)
  assert.ok(result.core.x[1] < 10)
  assert.ok(result.full.x[1] >= 190000)
  assert.equal(result.points.find((p) => p.x === 1)?.rows.length, 3)
})

test('uniform zero, split modes, small and empty cohorts produce usable finite extents', () => {
  assert.equal(axisRanges([], 'input'), null)
  for (const values of [[0], [0, 0, 0, 0, 0, 10000], [2, 2], [100, 100, 99.8], [0, 0, 0, 100, 100, 100]]) {
    const r = axisRanges(values, 'cache')!
    assert.ok(r.core[1] > r.core[0] && r.full[1] > r.full[0])
    assert.ok(r.core[0] >= 0 && r.core[1] <= 100)
  }
  const r = axisRanges([0, 0, 0, 0, 0, 1e8], 'input')!
  assert.ok(r.core[1] < 1)
  assert.ok(r.full[1] >= 1e8)
  assert.deepEqual(clampRange([2, 5], [0, 100]), [2, 5])
  assert.deepEqual(clampRange([95, 105], [0, 100]), [90, 100])
})

test('zero-ttft observations, unknown quotes, and overlap have separate missing counts', () => {
  const rows = [row(1, 0, 1000), row(2, 1, 0), row(3, null, 900), row(4, null, 0)]
  const points = chartPoints(rows, 'input', 'latency')
  assert.equal(points.total, 1)
  assert.deepEqual(points.missing, { x: 1, y: 1, both: 1 })
  assert.equal(axisValue(rows[0], 'input'), 0)
  assert.equal(axisValue(rows[0], 'cache'), 0)
  assert.equal(axisValue(rows[1], 'latency'), null)
})

test('latest completed 4h numerator is independent of rounded day rate and local costs', () => {
  const base = { ...raw(1, 7, 1800), success_rate_24h: 0.99, samples_24h: 100, cost_per_attempt: 0.23 }
  const r = normalizeListing(base, 'sample')!
  assert.deepEqual([recentSample(r)?.k, recentSample(r)?.n, axisValue(r, 'availability')], [3, 4, 75])
  assert.equal(axisValue(r, 'modeled'), 0.23)
  assert.equal(axisValue(r, 'settled'), null)
  const incomplete = normalizeListing(
    { ...base, windows: [...base.windows.slice(0, 2), { k: 0, n: 0, complete: true }] },
    'sample',
  )!
  assert.equal(axisValue(incomplete, 'availability'), null)
  assert.equal(recentSample(incomplete)?.n, 0)
  const partial = normalizeListing(
    { ...base, windows: [...base.windows.slice(0, 2), { k: 0, n: 1, complete: false }] },
    'sample',
  )!
  assert.equal(axisValue(partial, 'availability'), null)
  assert.equal(normalizeListing({ ...base, model: 'other' }, 'sample'), null)
  assert.equal(axisValue(normalizeListing({ ...base, pricing_currency: null }, 'sample')!, 'input'), null)
})

test('an isolated minority price mode cannot flatten a majority of nearly identical prices', () => {
  const values = [1, 1, 1, 1.1, 1.1, 1.2, 1.2, 500, 509, 521]
  const ranges = axisRanges(values, 'input')!
  assert.ok(ranges.core[1] < 3)
  assert.equal(values.filter((v) => v >= ranges.core[0] && v <= ranges.core[1]).length, 7)
  assert.ok(ranges.full[1] >= 521)
  const balanced = axisRanges([0, 0, 0, 0, 5, 5, 5, 5], 'input')!
  assert.ok(balanced.core[0] === 0 && balanced.core[1] >= 5)
})

test('retained market assumptions, commercial cash, and ledger evidence keep independent units', () => {
  const offer = {
    ...raw(1, 2, 1200),
    account_id: 7,
    cost_per_attempt: 0.12,
    objective_per_attempt: 0.14,
    p_success: 0.5,
    input_token_read_fraction: 0.4,
    cost_without_market_cache_prior_usd: 0.17,
  }
  const customer = {
    supplier_id: 1,
    channel_id: 101,
    account_id: 7,
    spend_complete: true,
    spend_usd: 0.006,
    settled_receipts: 3,
  }
  const r = normalizeListing(offer, 'sample', undefined, undefined, customer)!
  assert.equal(r.modeled_cached_input_fraction, 0.4)
  assert.equal(r.objective_per_delivery, 0.28)
  assert.equal(r.cost_without_market_cache_prior_usd, 0.17)
  assert.equal(axisValue(r, 'settled'), 0.002)
  assert.equal(
    axisValue(
      normalizeListing(offer, 'sample', undefined, undefined, { ...customer, listing_id: 990 })!,
      'settled',
    ),
    null,
  )
  assert.equal(
    axisValue(normalizeListing({ ...offer, exclusions: ['unsupported_price'] }, 'sample')!, 'modeled'),
    null,
  )
})
