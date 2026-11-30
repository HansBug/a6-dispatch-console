import { axisValue, listingKey, type Axis, type MarketListing } from './marketSignals.ts'
import type { Allocation, AllocationSnapshot } from './marketAllocation.ts'
import { fraction, shortSeller } from './presentation.ts'

type Tier = 'primary' | 'standby' | 'global' | 'other'
export interface RankedOffer {
  row: MarketListing
  tier: Tier
  allocation?: Allocation
}
const tierOrder: Record<Tier, number> = { primary: 0, standby: 1, global: 2, other: 3 }
const fields: Record<string, Axis> = {
  price: 'input',
  latency: 'latency',
  availability: 'availability',
  cache: 'cache',
  cost: 'modeled',
}
export function rankedOffers(
  rows: MarketListing[],
  snapshot: AllocationSnapshot,
  globalSelected: (sid: number) => boolean,
  sort: string,
): RankedOffer[] {
  const records = rows.map((row) => {
    const allocation = snapshot.targetAvailable ? snapshot.entries.get(listingKey(row)) : undefined
    let tier: Tier = 'other'
    if (allocation?.status === 'primary' && (allocation.share ?? 0) > 0) tier = 'primary'
    else if (allocation?.status === 'standby' && allocation.share === 0) tier = 'standby'
    else if (globalSelected(row.supplier_id)) tier = 'global'
    return { row, tier, allocation }
  })
  const desc = ['availability', 'cache', 'throughput'].includes(sort)
  const value = (r: MarketListing) =>
    sort === 'throughput' ? r.throughput_tps : axisValue(r, fields[sort] ?? 'latency')
  return records.sort((a, b) => {
    const tier = tierOrder[a.tier] - tierOrder[b.tier]
    if (tier) return tier
    if (a.tier === 'primary') {
      const purchase = b.allocation!.share! - a.allocation!.share!
      if (purchase) return purchase
    }
    const x = value(a.row),
      y = value(b.row)
    const comparison = x == null && y == null ? 0 : x == null ? 1 : y == null ? -1 : desc ? y - x : x - y
    return (
      comparison ||
      a.row.supplier_id - b.row.supplier_id ||
      a.row.channel_id - b.row.channel_id ||
      a.row.listing_id - b.row.listing_id
    )
  })
}
export function filterOffers(rows: RankedOffer[], scope: string, search: string) {
  const q = search.trim().toLowerCase()
  return rows.filter(({ row: m }) => {
    if (
      (scope === 'bound' && m.account_id == null) ||
      (scope === 'eligible' && m.exclusions?.length !== 0) ||
      (scope === 'available' && m.available !== true)
    )
      return false
    if (!q) return true
    if (/^s[1-9][0-9]*$/i.test(q)) return shortSeller(m.supplier_id).toLowerCase() === q
    return [
      shortSeller(m.supplier_id),
      m.supplier_name,
      m.channel_name,
      String(m.channel_id),
      String(m.listing_id),
    ].some((v) => v?.toLowerCase().includes(q))
  })
}
export function pagedOffers(rows: RankedOffer[], page: number, size: number) {
  return rows.slice((page - 1) * size, page * size)
}
export function offerTag(offer: RankedOffer, snapshot: AllocationSnapshot) {
  if (!snapshot.targetAvailable || (offer.tier !== 'primary' && offer.tier !== 'standby')) return ''
  return (
    (snapshot.basis === 'native' ? '' : '预计') +
    (offer.tier === 'primary' ? '采购 ' : '备用 ') +
    fraction(offer.allocation?.share)
  )
}
