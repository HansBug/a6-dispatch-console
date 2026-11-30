import { describe, expect, test } from 'vitest'
import { planComparison } from '../src/planComparison'
import { allocationSchema } from '../src/planSchema'
import { allocation, boundAllocation, off, stamp } from './fixtures/allocation'

const model = 'Fixture-Mixed-Model'
const compare = (snapshot: unknown) => planComparison(allocationSchema.parse(snapshot))
type Snapshot = ReturnType<typeof boundAllocation>

describe('same-snapshot market target comparison', () => {
  test('leaves old snapshots, closed and unconfirmed models, public-only searches and unchanged plans alone', () => {
    const bound = boundAllocation(model)
    expect(compare({ ...allocation(model), exposure: bound.exposure })).toBeNull()
    expect(compare({ ...bound, exposure: off })).toBeNull()
    expect(compare({ ...bound, exposure: { ...bound.exposure, effective: null } })).toBeNull()
    expect(compare({ ...bound, exposure: { ...bound.exposure, checked_at: null } })).toBeNull()
    expect(compare({ ...bound, latest: null })).toBeNull()
    expect(compare({ ...bound, status: 'running' })).toBeNull()
    const analysis = bound.latest.evidence.analysis
    analysis.executable.scope = 'full_public_search'
    expect(compare(bound)).toBeNull()
    analysis.executable.scope = 'bound_pool'
    analysis.market_target.accounts = [...bound.latest.plan.accounts]
    analysis.market_target.blocked_alternatives = []
    analysis.enrollment_targets = []
    expect(compare(bound)).toBeNull()
    analysis.market_target.accounts[0] = { ...analysis.market_target.accounts[0], share: 0.7 }
    analysis.market_target.accounts[1] = { ...analysis.market_target.accounts[1], share: 0.3 }
    expect(compare(bound)?.rows.map((row) => [row.currentShare, row.targetShare])).toEqual([
      [0.75, 0.7],
      [0.25, 0.3],
    ])
  })

  test('never assigns native or preparation credit to a conflicting scope, revision or incomplete target split', () => {
    const changes: ((snapshot: Snapshot) => void)[] = [
      (s) => {
        s.latest.evidence.analysis.executable.revision = 'other'
      },
      (s) => {
        s.latest.evidence.analysis.market_target.revision = 'other'
      },
      (s) => {
        s.latest.evidence.analysis.market_target.feasible = false
      },
      (s) => {
        Object.assign(s.latest.evidence.analysis.executable, { protocol: 'messages' })
      },
      (s) => {
        Object.assign(s.latest.evidence.analysis.market_target, { model: 'fixture-mixed-model' })
      },
      (s) => {
        s.latest.evidence.analysis.market_target.accounts[0].model = 'other'
      },
      (s) => {
        s.latest.evidence.analysis.enrollment_targets[0].model = 'other'
      },
      (s) => {
        s.latest.evidence.analysis.market_target.accounts[0].share = 0.01
      },
      (s) => {
        s.latest.evidence.analysis.market_target.accounts[1] =
          s.latest.evidence.analysis.market_target.accounts[0]
      },
      (s) => {
        s.latest.evidence.analysis.executable.feasible = false
      },
      (s) => {
        Object.assign(s.latest, { plan: null })
      },
      (s) => {
        s.latest.status = 'error'
      },
    ]
    for (const change of changes) {
      const snapshot = boundAllocation(model)
      change(snapshot)
      expect(compare(snapshot)).toBeNull()
    }
    const bound = boundAllocation(model)
    expect(compare({ ...bound, exposure: { ...bound.exposure, native_status: 'legacy' } })?.confirmed).toBe(
      false,
    )
  })

  test('strips non-public receipt fields and treats malformed acknowledgments as unconfirmed', () => {
    const snapshot = boundAllocation(model)
    const receipt = {
      supplier_id: 63,
      channel_id: 6,
      listing_id: 31,
      state: 'ready',
      checked_at: stamp,
      reason: null,
    }
    const withReceipt = (enrollment: unknown[]) => ({
      ...snapshot,
      exposure: { ...snapshot.exposure, enrollment_plan_id: snapshot.latest.id, enrollment },
    })
    const parsed = allocationSchema.parse(withReceipt([{ ...receipt, private_field: 'fixture-only' }]))
    expect(parsed.exposure.enrollment).toEqual([receipt])
    const comparison = compare(withReceipt([{ ...receipt, checked_at: 'invalid' }]))!
    expect(comparison.confirmed).toBe(true)
    expect(comparison.rows.find((row) => row.identity.listing_id === 31)?.receipt).toBeUndefined()
  })
})
