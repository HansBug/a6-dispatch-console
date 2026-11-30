import { z } from 'zod'
import { listingKey } from './marketSignals'
import { listingIdentity } from './schema'
import { listingEvidence, planBinding, validPlanBindings, type ModelAllocation } from './planSchema'

const revision = z.string().min(1)
const scopedListing = listingIdentity.extend({ model: z.string().optional() })
const blockedListing = scopedListing.extend({
  reason: z.enum(['existing_merchant_binding', 'binding_unavailable']),
  bound_channel_id: z.number().int().positive().optional(),
  bound_listing_id: z.number().int().positive().optional(),
})
const preparation = z.object({
  enrollment_targets: z.array(scopedListing.extend({ enrollment_basis: z.string().optional() })),
  binding_rechecks: z.array(scopedListing).default([]),
})
const scopeFields = { model: z.string().optional(), protocol: z.string().optional() }
const comparisonEvidence = z.object({
  revision,
  market_target_revision: revision,
  executable: z.object({
    ...scopeFields,
    scope: z.literal('bound_pool'),
    feasible: z.boolean(),
    revision,
    bootstrap_pending: z.boolean().optional(),
  }),
  market_target: z.object({
    ...scopeFields,
    feasible: z.literal(true),
    revision,
    accounts: z.array(planBinding),
    blocked_alternatives: z.array(blockedListing),
  }),
  ...preparation.shape,
  recovery: preparation
    .extend({ model: z.string(), protocol: z.string(), scope: z.literal('bound_pool') })
    .nullish(),
})

export function planComparison(allocation: ModelAllocation) {
  const { exposure, latest } = allocation
  if (!latest || !exposure.desired) return null
  if (
    latest.status !== allocation.status ||
    (allocation.status !== 'ready' && allocation.status !== 'infeasible')
  )
    return null

  const parsed = comparisonEvidence.safeParse(latest.evidence?.analysis)
  if (!parsed.success) return null
  const { executable, market_target, recovery } = parsed.data
  const plan = latest.plan
  const confirmedOpen = exposure.effective === true && !!exposure.checked_at
  if (!confirmedOpen && !executable.bootstrap_pending && !(recovery && allocation.status === 'infeasible'))
    return null
  const pending = recovery ?? parsed.data
  if (
    executable.feasible !== (allocation.status === 'ready') ||
    executable.feasible !== (plan?.feasible === true) ||
    executable.revision !== (plan?.revision ?? parsed.data.revision) ||
    market_target.revision !== (plan?.market_target_revision ?? parsed.data.market_target_revision) ||
    [executable, market_target, recovery].some(
      (entry) =>
        entry &&
        ((entry.model !== undefined && entry.model !== allocation.model) ||
          (entry.protocol !== undefined && entry.protocol !== allocation.protocol)),
    ) ||
    [...pending.enrollment_targets, ...pending.binding_rechecks, ...market_target.blocked_alternatives].some(
      (row) => row.model !== undefined && row.model !== allocation.model,
    ) ||
    !validPlanBindings(market_target.accounts, allocation.model, true)
  )
    return null

  const current = new Map((plan?.accounts ?? []).map((row) => [listingKey(row), row]))
  const target = new Map(market_target.accounts.map((row) => [listingKey(row), row]))
  const differs =
    current.size !== target.size ||
    [...target].some(([key, row]) => {
      const serving = current.get(key)
      return !serving || Math.abs(serving.share - row.share) > 0.00001 || serving.role !== row.role
    })
  if (!differs && !pending.enrollment_targets.length && !pending.binding_rechecks.length) return null

  const confirmed =
    confirmedOpen &&
    executable.feasible &&
    exposure.status === 'on' &&
    exposure.native_status !== 'legacy' &&
    exposure.applied_plan_id === latest.id
  const receiptForRun =
    exposure.enrollment_plan_id === latest.id && (confirmed || (!executable.feasible && recovery))
  const receipts = new Map(
    (receiptForRun ? (exposure.enrollment ?? []) : []).map((row) => [listingKey(row), row]),
  )
  const enrollments = new Map(pending.enrollment_targets.map((row) => [listingKey(row), row]))
  const rechecks = new Set(pending.binding_rechecks.map(listingKey))
  const blocked = new Map(market_target.blocked_alternatives.map((row) => [listingKey(row), row]))
  const market = listingEvidence(latest)
  const allListings = [
    ...current.values(),
    ...target.values(),
    ...pending.enrollment_targets,
    ...pending.binding_rechecks,
  ]
  const rows = [...new Map(allListings.map((row) => [listingKey(row), row]))].map(([key, identity]) => {
    const serving = current.get(key)
    const goal = target.get(key)
    const supplierName = market.get(key)?.supplier_name
    return {
      key,
      identity,
      name: typeof supplierName === 'string' ? supplierName : null,
      currentShare: serving?.share ?? 0,
      currentRole: serving?.role,
      targetShare: goal?.share ?? 0,
      targetRole: goal?.role,
      candidate: enrollments.has(key),
      recoverCapacity: enrollments.get(key)?.enrollment_basis === 'recovery_capacity',
      recheck: rechecks.has(key),
      blocked: blocked.get(key),
      receipt: receipts.get(key),
    }
  })
  rows.sort(
    (a, b) => b.currentShare - a.currentShare || b.targetShare - a.targetShare || a.key.localeCompare(b.key),
  )
  return {
    id: latest.id,
    confirmed,
    feasible: executable.feasible,
    appliedPlanId: exposure.applied_plan_id,
    gatewayOpen: exposure.checked_at ? exposure.effective : null,
    gateEnabled: exposure.gate_enabled,
    rows,
  }
}

export type PlanComparison = NonNullable<ReturnType<typeof planComparison>>
