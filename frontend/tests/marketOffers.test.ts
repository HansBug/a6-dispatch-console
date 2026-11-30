import { test } from 'vitest'
import assert from 'node:assert/strict'
import { rankedOffers, filterOffers, pagedOffers, offerTag } from '../src/marketOffers.ts'
import { normalizeListing } from '../src/marketSignals.ts'
import { allocationSnapshot } from '../src/marketAllocation.ts'
const raw = (sid: number, lid: number, price: number, available = true) =>
  normalizeListing(
    {
      model: 'm',
      supplier_id: sid,
      channel_id: 100 + sid,
      listing_id: lid,
      prices: { input: price },
      pricing_currency: 'USD',
      pricing_unit: 'per_1m_tokens',
      available,
      p50_ttft_ms: 1000 * price,
      cache_hit_state: 'zero',
    },
    'm',
  )!
const rows = [
  raw(10, 110, 2),
  raw(20, 120, 20),
  raw(30, 130, 10),
  raw(20, 121, 0.2),
  raw(50, 150, 0.01),
  raw(60, 160, 0.001),
  raw(10, 111, 0.001, false),
]
const snap = allocationSnapshot(
  'm',
  null,
  {
    model: 'm',
    mode: 'watch_only',
    market_status: 'fresh',
    observed_at: new Date(0).toISOString(),
    expires_at: new Date(2000).toISOString(),
    analysis: {
      feasible: true,
      accounts: [
        { ...rows[0], role: 'primary', share: 0.35 },
        { ...rows[1], role: 'primary', share: 0.65 },
        { ...rows[2], role: 'standby', share: 0 },
      ],
    },
  },
  null,
  1000,
)
test('target share controls tier before user sort/filter/pagination, unbound alternatives never gain purchase badges', () => {
  for (const sort of ['price', 'latency', 'cache']) {
    const ranked = rankedOffers(rows, snap, (s) => [10, 20, 30, 50].includes(s), sort)
    assert.deepEqual(
      ranked.slice(0, 3).map((r) => r.row.listing_id),
      [120, 110, 130],
    )
    assert.deepEqual(
      ranked.map((r) => r.tier),
      ['primary', 'primary', 'standby', 'global', 'global', 'global', 'other'],
    )
    assert.deepEqual(
      pagedOffers(ranked, 1, 2).map((x) => x.row.listing_id),
      [120, 110],
    )
    assert.equal(pagedOffers(ranked, 2, 2)[0].row.listing_id, 130)
    const filtered = filterOffers(ranked, 'all', 'S20')
    assert.deepEqual(
      filtered.map((v) => v.row.listing_id),
      [120, 121],
    )
    assert.match(offerTag(filtered[0], snap), /预计采购 65%/)
    assert.equal(offerTag(filtered[1], snap), '')
    assert.equal(offerTag(ranked[2], snap), '预计备用 0%')
    assert.equal(filterOffers(ranked, 'available', 'S10').length, 1)
  }
  const expired = { ...snap, targetAvailable: false }
  const noPlan = rankedOffers(rows, expired, () => false, 'price')
  assert.ok(noPlan.every((x) => x.tier === 'other' && offerTag(x, expired) === ''))
})
