import { z } from 'zod'
import { modelKey, publicRecord, type PublicAnalysis } from './portfolioSchema'
import { exposureSchema } from './exposure'
import { listingKey } from './marketSignals'
import { listingIdentity } from './schema'

const text = z.string().nullish()
const id = z.number().int().positive()
const fieldMap = z.record(z.string(), z.unknown())
const share = z.number().finite().min(0).max(1)
const count = z.number().int().nonnegative().nullish()
const load = z.number().finite().nonnegative().nullish()
export const planBinding = listingIdentity
  .extend({
    model: z.string().optional(),
    role: z.string(),
    share,
  })
  .passthrough()

const plan = z
  .object({
    model: modelKey,
    protocol: z.string(),
    feasible: z.boolean().nullable(),
    accounts: z.array(planBinding),
    revision: text,
    market_target_revision: text,
    continuity_state: text,
    continuity_reasons: z.array(z.string()).nullish(),
    normal_merchant_cap: share.nullish(),
    merchant_cap: share.nullish(),
    requested_forecast_per_hour: load,
    usable_forecast_per_hour: load,
    outage_coverage: z
      .object({
        primary_suppliers: count,
        covered_suppliers: count,
        full_demand_normal_cap: count,
        worst_usable_forecast_per_hour: load,
      })
      .nullish(),
  })
  .passthrough()
const summary = z.object({
  id,
  status: z.string(),
  calculated_at: text,
  reason: text,
})
const run = summary.extend({
  plan: plan.nullish(),
  evidence: publicRecord.partial({ model: true }).nullish(),
})
export const allocationSchema = z
  .object({
    model: modelKey,
    protocol: z.string(),
    status: z.enum(['queued', 'running', 'ready', 'infeasible', 'error', 'paused']),
    latest: run.nullable(),
    last_success: run.nullable(),
    history: z.array(summary),
    next_run_at: text,
    exposure: exposureSchema,
  })
  .superRefine((value, ctx) => {
    for (const record of [value.latest, value.last_success]) {
      if (
        (record?.evidence?.model && record.evidence.model !== value.model) ||
        (record?.evidence?.protocol && record.evidence.protocol !== value.protocol)
      ) {
        ctx.addIssue({ code: 'custom', message: '行情与当前型号或协议不一致' })
      }
      const strategy = record?.plan
      if (!strategy) continue
      if (
        strategy.model !== value.model ||
        strategy.protocol !== value.protocol ||
        !validPlanBindings(strategy.accounts, value.model, strategy.feasible)
      ) {
        ctx.addIssue({ code: 'custom', message: '方案与型号、协议或商户份额不一致' })
      }
    }
  })
export type ModelAllocation = z.infer<typeof allocationSchema>
export type PlanRun = z.infer<typeof run>
export type PlanBinding = z.infer<typeof planBinding>

export function validPlanBindings(rows: PlanBinding[], model: string, feasible: boolean | null) {
  return (
    rows.every((row) => row.model === undefined || row.model === model) &&
    new Set(rows.map(listingKey)).size === rows.length &&
    (feasible !== true || Math.abs(rows.reduce((sum, row) => sum + row.share, 0) - 1) <= 0.00001)
  )
}

export function currentPlan(allocation?: ModelAllocation) {
  return allocation?.status === 'ready' && allocation.latest?.plan?.feasible ? allocation.latest : null
}
export function marketEvidence(allocation?: ModelAllocation): PublicAnalysis | null {
  const evidence = allocation?.latest?.evidence?.market
    ? allocation.latest.evidence
    : allocation?.last_success?.evidence
  if (!allocation || !evidence?.market) return null
  return { ...evidence, model: allocation.model, protocol: allocation.protocol }
}
export function listingEvidence(run: PlanRun) {
  const evidence = run.evidence
  const readings = new Map<string, Record<string, unknown>>()
  for (const row of [
    ...(evidence?.market?.listings ?? []),
    ...z.array(fieldMap).catch([]).parse(evidence?.analysis?.accounts),
  ]) {
    const keys = listingIdentity.safeParse(row)
    if (keys.success) {
      const key = listingKey(keys.data)
      readings.set(key, { ...readings.get(key), ...row })
    }
  }
  return readings
}
export function merchantEstimates(run: PlanRun) {
  const readings = listingEvidence(run)
  return [...(run.plan?.accounts ?? [])]
    .sort((a, b) => b.share - a.share || a.supplier_id - b.supplier_id)
    .map((row) => ({ ...readings.get(listingKey(row)), ...row }) as typeof row)
}
