import { z } from 'zod'

const n = z.number().finite().nullish()
const s = z.string().nullish()
const b = z.boolean().nullish()
const id = z.number().int().positive()
export const listingIdentity = z.object({ supplier_id: id, channel_id: id, listing_id: id })
const weights = z.record(z.string(), z.number().finite().min(0).max(100.000001))
const failovers = z.record(z.string(), weights)
const history = z.object({ ts: s, revision: s, feasible: b, state: s, continuity_state:s, weights: weights.nullish(), failovers: failovers.nullish() })
const source = z.object({ ok: b, status: s, as_of: s })
const routing = z.object({
  authority: s, next_health_change_at: s, state: z.string(), serving: b, feasible: b, reason: s, revision: s, observed_at: s, expires_at: s,
  health_at: s, health_expires_at: s, native_verified_at: s, last_publication_at: s, group_id: id, channel_id: id,
  cap: n, weights: weights.nullish(), effective_weights: weights.nullish(), failovers: failovers.nullish(),
  down: z.array(id).nullish(), eligible_count: n, interval_seconds: n, health_interval_seconds: n,
  forecast_per_hour: n, last_feasible: history.nullish(), market_scope: s, market_asof: s,
  continuity_first:b, continuity_state:s, control_stale:b, normal_cap:n, target_basis:s, target_valid_until:s,
  continuity_mode:s, usable_forecast_per_hour:n, requested_forecast_per_hour:n,
  stages: z.record(z.string(), z.boolean()).optional(), cycle_at: s,
})
const activity = z.object({
  metered_requests:n, input_tokens:n, output_tokens:n, cached_input_tokens:n, cache_creation_input_tokens:n, cache_token_sample_count:n, cache_read_fraction:n, generated_tps:n,tps_samples:n,
  outcome_samples: n, meter_only_requests: n, attempts: n, native_attempts: n, native_new_attempts:n, legacy_attempts: n, completed: n, new_attempts: n, affinity_attempts: n, verified: n, p50_ttft_ms: n, p95_ttft_ms: n,
  ttft_samples: n, receipts: n, settled_receipts: n, spend_usd: n, quota_units: n, spend_complete: b,
})
const stats = activity.extend({
  window_start: s, window_end: s, window_complete: b, a6_data_through: s, native_customer_amount_usd: n,
  window_fully_settled: b, settlement_delay_seconds: n, settlement_pending: b, ledger_age_seconds: n,
  unmatched_provider_receipts_full_window: n, slots: n, slots_unlimited:b, busy: n,
})
const pinPrice = z.object({charge_type:s, pricing_currency:s, pricing_unit:s, price_micros:z.record(z.string(), n)})
const tokenObservation = z.object({
  used_units:n, remaining_units:n, allocated_lifetime_units:n, unlimited_quota:b, status:n, enabled:b, pinned:b,
  route_effective:b, auto_accept:b, auto_accept_bps:n, reason:s, read_status:s, verified_at:s, price:pinPrice.nullish(),
})
const merchant = activity.extend({
  supplier_id: id, channel_id: id, listing_id:id.nullish(),selection_state:s,selected:b,color:s, account_id: id, share: n, effective_share: n, role: s, concurrency: n,
  observed_new_share:n, a6_quota:tokenObservation.nullish(),
  native_quota:z.object({used_usd:n,limit_usd:n,concurrency:n}).nullish(),
  busy: n, priority: n, schedulable: b, tier: s, exclusion_reasons: z.array(z.string()).nullish(), market_p50_ttft_ms: n,
  modeled_capacity_per_hour: n, local_qualified: b, new_count: n,
})
const request = z.object({
  supplier_id: id, channel_id: id, account_id: id, ts: s, completed_at: s, kind: s, source: s, plan_version: s, outcome: s,
  ttft_ms: n, billing_status: s, settlement: s, quota_units: n, cost_usd: n, fallback_used: b, actual_channel_id: n,
  route_evidence: s, input_tokens:n,output_tokens:n,cached_input_tokens:n,cache_creation_input_tokens:n,
})
const trial = z.object({
  positive_accounts:n,fixture_users:n,fixture_user_concurrency:n,standby_account_id:n,all_trial_requests:n,all_trial_successes:n,
  clients: n, requests: n, successes: n, errors: n, elapsed_ms: n, peak_inflight: n, queued_at_sample: n,
  native_inflight_at_sample: n, client_p50_ms: n, client_p95_ms: n, user_cap: n, account_cap: n,
  peak_per_account: z.record(z.string(), n).nullish(), status_counts: z.record(z.string(), n).nullish(),
})
const pressure = trial.extend({
  runtime_verified_at:s,tested_image: s, tested_image_id: s, runtime_image: s, runtime_image_id: s, roster_matches_current: b, routing:s, native_configured_slots: n, native_verified_at: s, downstream_user_concurrency: n, kind: s, asof: s,
  external_provider_calls: n, image: s, image_id: s, native_image: s, native_image_id: s, evidence_status: s, archival: b,
  single_user: trial.nullish(), single_user_overflow: trial.nullish(), standby_workload: trial.nullish(),
  history:z.array(z.object({kind:s,asof:s,evidence_status:s,tested_image:s,peak_inflight:n,requests:n})).nullish(),
})
const budget = z.object({ profile:s, hard_total_usd: n, quota_per_usd: n, per_key_units: n, total_hard_key_quotas_units: n, automatic_paid_probe: b })
export const overviewSchema = z.object({
  model: z.string().min(1).max(120), hours: z.union([z.literal(1),z.literal(6),z.literal(24)]),
  generated_at: z.string(), routing, stats, merchants: z.array(merchant), history: z.array(history),
  requests: z.array(request), procurement:z.record(z.string(), z.unknown()).nullish(), availability: z.record(z.string(), source), pressure: pressure.nullish(), budget: budget.nullish(),
})
const windowEndpoint = z.union([z.string(), z.number()]).nullish()
const windowRange = z.object({ start: windowEndpoint, end: windowEndpoint })
const windowSample = z.object({ k: n, n, rate: n, wilson: n, complete: b })
const quote = z.object({ input: n, output: n, cache_read: n, cache_write: n, per_request: n })
const listing = listingIdentity.extend({
  pricing_currency: s, pricing_unit: s, charge_type: s, success_rate_24h:n,success_rate_7d:n,quote_cost_per_attempt_usd:n,modeled_capacity_per_hour:n,market_mean:n, cache_constraint_index:n,last_success_at:s,
  supplier_name: s, channel_name: s, account_id: n,
  merchant_url: s, listing_url: s, available: b, badge: s, bond_usd: n, p50_ttft_ms: n, throughput_tps: n,
  cache_state: s, cache_index: n, prices: quote.nullish(), windows: z.array(windowSample).nullish(),
  exclusions: z.array(z.string()).nullish(),
})
const fields = z.record(z.string(), z.unknown())
const scored = listing.extend({
  share: n, role: s, p_success: n, cost_per_attempt: n, capacity_per_hour: n, local_qualified: b, local_outcomes: n,
  native_account_url: s, native_account_name: s, economics: fields.nullish(), observed: fields.nullish(),
}).passthrough()
export const insightsSchema = z.object({
  model: z.string().min(1).max(120), group_id: id, generated_at: s, hours: z.union([z.literal(1),z.literal(6),z.literal(24)]),
  market: z.object({
    as_of: s, scope: s, public_total: n, exact_listings: n, supplier_count: n, windows: z.array(windowRange).nullish(),
    listings: z.array(listing), status: s,
  }).passthrough(),
  decision: z.object({
    as_of: s, scope: s, revision: s, windows: z.array(windowRange).nullish(), policy: fields.nullish(),
    feasible:b, state:s,policy_source:s,score_logged_at:s,has_exact_quote:b, metrics: fields.nullish(), constraints: z.unknown().optional(), scenarios: z.unknown().optional(), accounts: z.array(scored),
    status: s,
  }).passthrough(),
  links: z.record(z.string(), s).optional(),
}).passthrough()
export type Overview = z.infer<typeof overviewSchema>
export type Insights = z.infer<typeof insightsSchema>
export type Merchant = z.infer<typeof merchant>
export type Listing = z.infer<typeof listing>
export type Scored = z.infer<typeof scored>
export type Trial = z.infer<typeof trial>
export type Weights = Record<string, number>
export type Hours = Overview['hours']
