import { Activity } from '@lucide/vue'
import OpenAIMark from './components/OpenAIMark.vue'
import AnthropicMark from './components/AnthropicMark.vue'
import type { PoolSummary } from './portfolioSchema'
import { finite } from './presentation'
export function identity(model: string, vendor?: unknown) {
  const key = typeof vendor === 'string' ? vendor.toLowerCase() : 'other'
  const name = model
  if (key === 'openai') return { icon: OpenAIMark, color: 'teal', vendor: 'OpenAI', name }
  if (key === 'anthropic') return { icon: AnthropicMark, color: 'copper', vendor: 'Anthropic', name }
  return { icon: Activity, color: 'neutral', vendor: '其他厂商', name }
}
export function poolName(m: PoolSummary) {
  return m.display_name && m.display_name !== m.model
    ? m.display_name
    : identity(m.model, m.vendor ?? m.provider).name
}
export function nativeState(s: unknown) {
  return (
    (
      {
        serving: '原生服务中',
        degraded: '服务中 · 冗余降级',
        halted: '已暂停首派',
        unavailable: '原生状态待核',
        not_onboarded: '暂无原生记录',
        failover: '故障接管',
      } as Record<string, string>
    )[String(s)] ?? '原生状态待核'
  )
}
export function marketState(
  status: unknown,
  expiresAt?: unknown,
  asOf?: unknown,
  freshness?: unknown,
  latest?: unknown,
) {
  const expiry = typeof expiresAt === 'string' ? Date.parse(expiresAt) : NaN
  const now = typeof asOf === 'string' ? Date.parse(asOf) : Date.now()
  if (freshness === 'expired' || (Number.isFinite(expiry) && Number.isFinite(now) && now >= expiry))
    return '快照已到期'
  if (freshness === 'future') return '采样时间待核'
  if ((latest === 'failed' && freshness === 'fresh') || (status === 'stale' && Number.isFinite(expiry)))
    return '沿用上次快照'
  return (
    (
      {
        fresh: '采集正常',
        ok: '已核验',
        stale: '上次快照',
        source_unavailable: '采集不可用',
        unlisted: '暂无精确挂牌',
        pending: '等待采样',
        partial: '部分记录',
      } as Record<string, string>
    )[String(status)] ?? '待核验'
  )
}
export function currentMarket(m: PoolSummary, asOf?: unknown) {
  return marketState(m.market_status, m.market_expires_at, asOf, m.data_freshness, m.latest_collection)
}
export function proto(s: unknown) {
  return (
    (
      {
        responses: 'OpenAI Responses',
        messages: 'Anthropic Messages',
        anthropic_messages: 'Anthropic Messages',
        chat: 'Chat Completions',
        chat_completions: 'Chat Completions',
      } as Record<string, string>
    )[String(s)] ?? (typeof s === 'string' ? s : '协议待核')
  )
}
export function totalKnown(values: unknown[]) {
  const known = values.filter(finite)
  return { total: known.length ? known.reduce((a, b) => a + b, 0) : null, count: known.length }
}

export function scheduleState(value: unknown) {
  const names: Record<string, string> = {
    applied: '已应用',
    disable_pending: '暂停待生效',
    enable_pending: '启用待生效',
    archive_pending: '归档待生效',
    pending_revision: '新版本待应用',
    bootstrap: '初始配置',
    catalog_unavailable: '登记表待核',
    scheduled: '采样中',
    paused: '已暂停',
    archived: '已归档',
  }
  return names[String(value)] ?? '待回读'
}
