export const stamp = '2026-01-02T04:30:00Z'
export const off = {
  desired: false,
  effective: false,
  status: 'off',
  version: 2,
  reason: null,
  checked_at: stamp,
  applied_plan_id: null,
  group_id: null,
  channel_id: null,
}
export function modelRow(model: string, protocol = 'responses') {
  return {
    model,
    protocol,
    display_name: model,
    vendor: 'other',
    mode: 'managed',
    enabled: true,
    interval_seconds: 300,
    ttl_seconds: 900,
    revision: 1,
    aliases: [],
  }
}
export function allocation(model: string, protocol = 'responses') {
  const accounts = [
    { model, supplier_id: 17, channel_id: 2, listing_id: 11, role: 'primary', share: 0.75 },
    { model, supplier_id: 42, channel_id: 3, listing_id: 12, role: 'primary', share: 0.25 },
  ]
  const observations = accounts.map((row, i) => ({
    ...row,
    supplier_name: i ? '北方商户' : '南方商户',
    local_outcomes: i ? 0 : 8,
    local_failures: i ? 0 : 1,
    local_streams_judged: i ? 0 : 7,
    last_sample_at: i ? null : stamp,
    verified_receipts: i ? 0 : 4,
    reliability_local_weight: i ? 0 : 0.4,
    latency_local_weight: i ? 0 : 0.3,
    price_local_weight: i ? 0 : 0.2,
    cache_local_weight: i ? 0 : 0.1,
    p_success: 0.97,
    input_token_read_fraction: 0.22,
    cost_per_attempt: i ? 0.007 : 0.005,
    p50_ttft_ms: 500,
    planning_ttft_ms: 600,
    pricing_unit: 'per_1m_tokens',
    pricing_currency: 'USD',
    prices: { input: 1, output: 2 },
    available: true,
  }))
  const latest = {
    id: 21,
    calculated_at: stamp,
    reason: null,
    status: 'ready',
    plan: { model, protocol, feasible: true, asof: stamp, revision: 'fixture', accounts },
    evidence: {
      market: { asof: stamp, listings: observations, exact_listings: 2 },
      analysis: {
        accounts: observations,
        telemetry: {
          sample_requests: 8,
          meter_only_requests: 0,
          failed_requests: 1,
          verified_receipts: 4,
          last_sample_at: stamp,
          source: 'native_and_market',
        },
      },
      procurement: {},
      source: {},
      native: { observed: true },
    },
  }
  return {
    model,
    protocol,
    status: 'ready',
    latest,
    last_success: latest,
    next_run_at: null,
    history: [{ id: 21, calculated_at: stamp, status: 'ready', reason: null }],
    exposure: { ...off },
  }
}

export function boundAllocation(model: string, protocol = 'responses') {
  const snapshot = allocation(model, protocol)
  const { plan, evidence } = snapshot.latest
  const [incumbent, retained] = plan.accounts
  const alternate = { ...incumbent, channel_id: 9, listing_id: 90, share: 0.25 }
  const candidate = { ...incumbent, supplier_id: 63, channel_id: 6, listing_id: 31, share: 0.45 }
  const standby = { ...candidate, supplier_id: 84, listing_id: 32, share: 0, role: 'standby' }
  const targets = [candidate, standby]
  const latest = {
    ...snapshot.latest,
    plan: { ...plan, enrollment_targets: targets, market_target_revision: 'fixture-market-target' },
    evidence: {
      ...evidence,
      market: {
        ...evidence.market,
        listings: [
          ...evidence.market.listings,
          { ...alternate, supplier_name: '南方商户' },
          { ...candidate, supplier_name: '备选商户' },
          { ...standby, supplier_name: '备用商户' },
        ],
      },
      analysis: {
        ...evidence.analysis,
        revision: plan.revision,
        market_target_revision: 'fixture-market-target',
        market_target: {
          feasible: true,
          revision: 'fixture-market-target',
          accounts: [alternate, { ...retained, share: 0.3 }, candidate, standby],
          blocked_alternatives: [
            { ...alternate, reason: 'existing_merchant_binding', bound_channel_id: 2, bound_listing_id: 11 },
          ],
        },
        executable: {
          scope: 'bound_pool',
          binding_source: 'exposure_registry',
          feasible: true,
          revision: plan.revision,
          accounts: plan.accounts,
        },
        enrollment_targets: targets,
      },
    },
  }
  return {
    ...snapshot,
    latest,
    last_success: latest,
    exposure: {
      ...off,
      status: 'on',
      native_status: 'open',
      desired: true,
      effective: true,
      applied_plan_id: latest.id,
      reason: 'enrollment_pending',
    },
  }
}
