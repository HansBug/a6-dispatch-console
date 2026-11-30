import { z } from 'zod'
import { exposureSchema } from './exposure'
import { insightsSchema, overviewSchema } from './schema'
const n = z.number().finite().nullish(),
  t = z.string().nullish(),
  b = z.boolean().nullish()
const obj = z.record(z.string(), z.unknown())
export const modelKey = z
  .string()
  .min(1)
  .max(120)
  .regex(/^[a-zA-Z0-9][a-zA-Z0-9_.:-]*$/)
const signals = z.object({
  lowest_input_usd_per_million: n,
  lowest_output_usd_per_million: n,
  median_p50_ttft_ms: n,
  median_success_rate_24h: n,
  median_cache_index: n,
  available_listings: n,
  priced_listings: n,
  ttft_listings: n,
  success_listings: n,
  cache_listings: n,
})
const summary = z
  .object({
    model: modelKey,
    exposure: exposureSchema.optional(),
    vendor: t,
    provider: t,
    enabled: b,
    desired_enabled: b,
    schedule_status: t,
    watch_enabled: b,
    vendor_name: t,
    archived: b,
    archived_at: t,
    configuration_status: t,
    registry_revision: n,
    applied_registry_revision: n,
    display_name: t,
    aliases: z.array(z.string()).nullish(),
    mode: t,
    protocol: t,
    market_status: t,
    market_as_of: t,
    market_expires_at: t,
    market_last_attempt_at: t,
    data_freshness: t,
    latest_collection: t,
    listed_suppliers: n,
    eligible_suppliers: n,
    exact_listings: n,
    selection_mode: t,
    native_status: t,
    group_id: n,
    channel_id: n,
    usage_status: t,
    dispatched: n,
    verified_receipts: n,
    settled_amount_usd: n,
    success_rate: n,
    p50_ttft_ms: n,
    cache_read_fraction: n,
    market_signals: signals.nullish(),
  })
  .passthrough()
export const registrySchema = z.object({
  as_of: t,
  hours: z.union([z.literal(1), z.literal(6), z.literal(24)]),
  models: z.array(summary),
  archived_models: z.array(summary).nullish(),
  registry_revision: n,
  global: obj.nullish(),
  sources: z.unknown().optional(),
})
const publicMarket = z
  .object({
    asof: z.union([z.string(), z.number()]).nullish(),
    scope: t,
    public_search_total: n,
    exact_listings: n,
    suppliers: n,
    protocol_counts: z.record(z.string(), n).nullish(),
    listings: z.array(obj).default([]),
  })
  .passthrough()
export const publicRecord = z
  .object({
    model: modelKey,
    display_name: t,
    aliases: z.array(z.string()).nullish(),
    protocol: t,
    mode: t,
    market_status: t,
    observed_at: t,
    expires_at: t,
    last_attempt_at: t,
    data_freshness: t,
    latest_collection: t,
    market: publicMarket.nullish(),
    analysis: obj.nullish(),
    procurement: obj.nullish(),
    history: z.array(obj).nullish(),
    source: z.unknown().optional(),
  })
  .passthrough()
export const detailSchema = z.object({
  as_of: t,
  hours: z.union([z.literal(1), z.literal(6), z.literal(24)]),
  model: modelKey,
  protocol: t,
  native_status: t,
  usage_status: t,
  colors: obj.nullish(),
  overview: overviewSchema.nullish(),
  insights: insightsSchema.nullish(),
  market: publicRecord.nullish(),
  sources: z.unknown().optional(),
})
export type Registry = z.infer<typeof registrySchema>
export type PoolSummary = z.infer<typeof summary>
export type PoolDetail = z.infer<typeof detailSchema>
export type PublicAnalysis = z.infer<typeof publicRecord>
