import { z } from 'zod'
import { listingIdentity } from './schema'

const id = z.number().int().positive().nullish()
const text = z.string().nullish()
const enrollmentReceipt = listingIdentity.extend({
  state: z.enum(['ready', 'pending']),
  reason: text,
  checked_at: z.iso.datetime({ offset: true }),
})
export const exposureSchema = z.object({
  desired: z.boolean(),
  effective: z.boolean().nullable(),
  status: z.enum(['off', 'pending', 'on', 'error']),
  version: z.number().int().positive(),
  reason: text,
  checked_at: text,
  applied_plan_id: id,
  group_id: id,
  channel_id: id,
  applied_revision: text,
  native_status: text,
  gate_enabled: z.boolean().nullish(),
  enrollment_plan_id: id,
  enrollment: z.array(enrollmentReceipt).catch([]).optional(),
})
export type Exposure = z.infer<typeof exposureSchema>
export function exposureLabel(state: Exposure) {
  if (state.status === 'error') return '发布失败'
  if (state.status === 'pending') return '发布中'
  if (state.status === 'on' && state.desired && state.effective === true && state.checked_at)
    return state.native_status === 'legacy' ? '已开放 · 既有配置' : '已生效'
  if (state.status === 'off' && !state.desired && state.effective !== true) return '未开放'
  return '等待回读'
}

export function newestExposure(previous: Exposure | undefined, next: Exposure) {
  if (!previous) return next
  if (previous.version !== next.version) return previous.version > next.version ? previous : next
  const oldTime = Date.parse(previous.checked_at ?? ''),
    newTime = Date.parse(next.checked_at ?? '')
  return Number.isFinite(oldTime) && (!Number.isFinite(newTime) || oldTime > newTime) ? previous : next
}
