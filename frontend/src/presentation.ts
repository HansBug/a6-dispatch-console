import { workspace } from './instance.ts'
import type { Weights } from './schema.ts'

export const unknown = '—'
export const finite = (v: unknown): v is number => typeof v === 'number' && Number.isFinite(v)
export function numberText(v: unknown, decimals = 0): string {
  return finite(v) ? v.toLocaleString('en-US', { maximumFractionDigits: decimals }) : unknown
}
export const pct = (v: unknown, digits = 2) => finite(v) ? numberText(v, digits) + '%' : unknown
export const fraction = (v: unknown, digits = 2) => finite(v) ? pct(v * 100, digits) : unknown
export const usd = (v: unknown, max = 6) => finite(v) ? '$' + numberText(v, max) : unknown
export const seconds = (ms: unknown) => finite(ms) ? numberText(ms / 1000, 2) + ' 秒' : unknown
export const yes = (v: unknown, positive='是', negative='否') => v === true ? positive : v === false ? negative : '待核验'
export const attr = (v: unknown, k: string) => v && typeof v === 'object' && !Array.isArray(v) ? (v as Record<string, unknown>)[k] : undefined
export const records = (v: unknown): Record<string, unknown>[] => Array.isArray(v) ? v.filter(r => r && typeof r === 'object' && !Array.isArray(r)) : []
export const entries = (v: unknown): [string, unknown][] => v && typeof v === 'object' && !Array.isArray(v) ? Object.entries(v) : []
export const textValue = (v: unknown) => typeof v === 'string' && v ? v : unknown

const dateFormat = new Intl.DateTimeFormat('zh-CN', { timeZone:'Asia/Shanghai', year:'numeric', month:'2-digit', day:'2-digit', hour:'2-digit', minute:'2-digit', second:'2-digit', hourCycle:'h23' })
export function timeText(v: unknown, mode: 'full'|'short'|'clock' = 'full') {
  if (typeof v !== 'string' && !finite(v)) return unknown
  const d = new Date(typeof v === 'number' && v < 1e11 ? v * 1000 : v)
  if (!Number.isFinite(d.getTime())) return unknown
  const out = dateFormat.format(d)
  return mode === 'clock' ? out.slice(-8) : mode === 'short' ? out.slice(5, -3) : out
}
export function officialUrl(value: unknown): string | null {
  if (typeof value !== 'string') return null
  try {
    const u = new URL(value)
    return !u.username && !u.password &&
      (u.origin === workspace.api_origin || u.origin === workspace.market_origin) ? u.href : null
  } catch { return null }
}
export function nativeAccountLink(raw: unknown, groupId: number) {
  const base = nativeLink('accounts')
  if (!base || typeof raw !== 'string') return base
  try {
    const u = new URL(raw)
    const ref = new URL(base)
    if (u.origin !== ref.origin || u.username || u.password || u.pathname !== ref.pathname) return base
    const name=u.searchParams.get('search'), group=u.searchParams.get('group')
    if (name && /^A6 S[0-9]+(?: [a-zA-Z0-9. -]+)?$/.test(name) && group === String(groupId)) {
      ref.searchParams.set('search',name);ref.searchParams.set('group',group)
    }
    return ref.href
  } catch { return base }
}
export function sellerTitle(m: {supplier_id:number;supplier_name?:string|null}) {
  return m.supplier_name && !/^Supplier ID [0-9]+$/i.test(m.supplier_name) ? m.supplier_name : shortSeller(m.supplier_id)
}
export type NativePage = 'groups'|'accounts'|'usage'|'channels'
const nativePaths: Record<NativePage, string> = { groups:'/admin/groups', accounts:'/admin/accounts', usage:'/admin/usage', channels:'/admin/channels/pricing' }
export function nativeLink(key: NativePage) {
  return workspace.native_origin ? new URL(nativePaths[key], workspace.native_origin).href : undefined
}
export { sellerColor as supplierColor } from './merchantVisuals.ts'
export const shortSeller = (id: unknown) => finite(id) || (typeof id === 'string' && /^\d+$/.test(id)) ? 'S' + id : unknown
export function slotLimit(n: unknown, unlimited: unknown = false) {
  return unlimited === true || n === 0 ? '不限' : numberText(n)
}
export function keyLimit(row?: { unlimited_quota?: boolean|null; remaining_units?: number|null }|null) {
  if (row?.unlimited_quota === true) return '按量 · 不限额'
  return finite(row?.remaining_units) ? numberText(row.remaining_units) + ' 单位' : unknown
}

export function weightAt(weights: Weights|null|undefined, id: string|number): number|null {
  if (!weights) return null
  return weights[String(id)] ?? 0
}
interface Version {
  revision?: string|null
  ts?: string|null
  weights?: Weights|null
  failovers?: Record<string, Weights>|null
}
interface ScenarioRoute {
  revision?: string|null
  state?: string
  weights?: Weights|null
  effective_weights?: Weights|null
  failovers?: Record<string, Weights>|null
  last_feasible?: Version|null
}
export interface Scenario {id:string; label:string; weights: Weights|null; note:string; revision?:string|null}
export function allocationScenarios(r: ScenarioRoute): Scenario[] {
  const list: Scenario[] = [
    { id:'live', label:'当前生效', weights:r.effective_weights ?? null, note:'按原生配置及健康状态核验的新会话份额。', revision:r.revision },
    { id:'base', label:'常态配置', weights:r.weights ?? null, note:'当前策略版本保存的常态首派份额。', revision:r.revision },
  ]
  const last=r.last_feasible
  if (last?.weights) list.push({ id:'last', label:'最近可行版本', weights:last.weights, note:'历史已发布方案 · '+timeText(last.ts), revision:last.revision })
  for (const [sid, w] of Object.entries(r.failovers ?? {})) {
    list.push({ id:'case-'+sid, label:shortSeller(sid)+' 停供', weights:w, note:'当前版本已保存的单故障预案。切换视图只用于查看。', revision:r.revision })
  }
  if (last?.failovers && (!Object.keys(r.failovers ?? {}).length || last.revision !== r.revision)) {
    for (const [sid, w] of Object.entries(last.failovers))
      list.push({ id:'last-'+sid, label:'历史 · '+shortSeller(sid)+' 停供', weights:w, note:'最近可行版本的单故障预案 · '+timeText(last.ts), revision:last.revision })
  }
  return list
}
export function pressureMode(kind: unknown) { return kind === 'isolated_native_direct' ? 'direct' : kind === 'isolated_native_synthetic' ? 'historical' : 'unknown' }
const translations: Record<string,string> = {
  exposure_closed:'已关闭对外服务',
  normal_concentration_unattainable: '当前供给无法满足常态集中度',
  insufficient_evidenced_capacity: '已知容量不足以承接全部预测需求',
  full_normal_outage_coverage_unavailable: '有停供场景无法在常态集中度下承接全部负载',
  market_badge_below_preference: '挂牌认证低于优选等级', market_first_token_unmeasured: '挂牌首字时间尚无实测',
  market_history_below_preference: '挂牌历史样本低于优选标准', recent_success_from_native:'近期成功来自原生实测',
  thin_market_history_native_evidence: '市场样本偏少，已参考原生实测容量', ttft_from_native:'首字时间采用原生实测',
  slow_merchant_required: '需要使用首字较慢的商户', native_evidence_required: '部分商户依赖本地实测准入',
  portfolio_quality_target_unattainable: '预计交付质量低于目标',
  unmeasured_capacity: '部分容量依据需求先验估计', market_cache_target_unattainable: '已知供给未达到市场缓存目标',
  no_exact_model_protocol_listings: '没有匹配此型号和协议的挂牌',
  no_supply: '没有可用商户',
  market_snapshot_expired: '市场快照已过期，等待重新采集', invalid_market_snapshot: '市场快照不完整',
  sub2api_usage: '原生用量记录', invalid_planning_policy: '采购策略配置无效',
  market_unavailable: '暂时无法获取市场挂牌', telemetry_unavailable: '暂时无法读取近期实测',
  awaiting_fresh_plan: '等待最新可行的采购方案', superseded: '设置已有更新，等待下一次回读',
  native_readback_unverified: '原生网关尚未确认配置', native_write_failed: '原生网关配置写入失败',
  incompatible_gateway: '当前 Sub2API 网关缺少模型开关能力。请升级到支持 Responses、Chat Completions 和 Messages 三种协议采购调度的版本，再重试发布。',
  enrollment_pending: '候选商户正在准备，核验后参与后续分配',
  issuance_unconfirmed: '已发起签发，等待回执', preparation_timeout: '准备超时，等待重试', stale_plan: '方案已过期，等待新快照',
  incumbent_binding: '沿用现有商户绑定', existing_merchant_binding: '同商户已有可用挂牌',
  binding_unavailable: '既有绑定不可用', binding_scope_unavailable: '暂时无法核验已绑定商户',
  no_tradeable_bound_capacity: '本轮已绑定商户没有可成交容量', native_member_unavailable: '原生账户暂不可用',
  native_unavailable: '原生网关暂时不可用', provider_unavailable: '供应商接口暂时不可用',
  ownership_conflict: '原生资源与登记的归属不一致', binding_unverified: '商户渠道绑定尚待核验',
  price_changed: '挂牌价格已变更，等待重算', plan_unavailable: '采购方案暂时不可用',
  closed_inflight_possible: '已停止接受新请求，已有请求可能仍在处理',

  degraded:'服务中 · 冗余降级', protected:'单故障已覆盖', normal:'常态首派目标', outage_plan:'已保存的停供预案',
  surviving_primary:'健康主用商户重新分配', standby_capacity:'按健康备用容量接管', capacity_redistribution:'按健康商户容量重新分配', draining:'仅续接已有会话',
  archived_native_image:'历史原生镜像的隔离实测',
  no_healthy_selected_supplier:'当前没有可承接新首派的健康商户', no_tradeable_capacity:'无可成交容量',
  protected_at_maximum_service:'单故障覆盖下的可用需求', degraded_at_maximum_service:'降级服务下的可用需求',
  zero_requested_demand:'本轮预测需求为零', continuous:'连续采购', read_unavailable:'读取失败', ready:'已核验',
  token_disabled:'Key 已停用', token_exhausted:'有限 Key 额度耗尽', key_profile_mismatch:'Key 配置不符',
  pin_missing:'缺少固定渠道', pin_identity_conflict:'固定绑定不符', pin_fallback:'绑定发生兜底', pin_ineffective:'固定路由未生效',
  paused_price_changed:'因价格变化暂停', listing_unavailable:'挂牌不可用', price_terms_changed:'计价条款已变',
  pin_quote_mismatch:'绑定与当前报价不符', price_policy_pending:'价格策略待确认',
  selection_already_owned:'已持有本轮选中商户', below_replan_saving:'改善幅度未达换线门槛', full_market_infeasible:'暂无可行市场方案',
  new_merchant_selected:'已选中新商户', owned_account_limit:'已达持有账号上限', awaiting_full_market_and_telemetry:'等候行情与用量观测',
  awaiting_verified_native_channel_commit:'等待原生渠道回读', awaiting_wallet_observation:'等待共享钱包读数',
  global_wallet_depleted:'共享钱包余额耗尽', enrollment_deferred:'新增商户待核', enrolled:'已纳入采购', recovered_committed_inventory:'已恢复核验清单',
  native_meter_and_prior:'原生 token 样本与工作负载先验', configured_request_prior:'配置的请求先验',
  market_ttft_above_preference:'挂牌首字高于优选值', procurement:'采购观测', native_health_publication:'原生健康发布',
  awaiting_binding_observation:'等待商户绑定回读', a6_route_unavailable:'固定采购渠道不可用', buyer_prices:'买方可成交报价',
  no_evidenced_capacity:'缺少可核验容量',
  native_quota_publication:'原生账号限额回读',
  market_reuse_prior:'公开市场缓存复用先验',market_and_observed_tokens:'市场先验与本地实测 token',workload_and_observed_tokens:'工作负载假设与本地实测 token',
  single_loss_cap_50:'单故障 · 50% 上限',single_loss_cap_100:'单故障 · 100% 上限',normal_only_cap_50:'常态 · 50% 上限',
  'infeasible under market evidence, trust, concentration, capacity and configured outage scenarios':'当前挂牌证据、认证、集中度、容量和停供预案约束下没有可行配比。',
  optimal:'最优',unproven:'未证最优',market_cache_prior:'市场缓存先验',market_prior_and_observed_tokens:'市场先验与实测 token',a6_funding_depleted:'A6 商户额度耗尽',procurement_quiesce:'计划替换，暂停新增采购', current_configuration:'按当前配置重建', recorded:'已存档参数', no_data:'无数据',
  sub2_native:'Sub2API 原生派单', legacy_edge:'历史入口', native_dispatch:'原生派单记录',
  matched_native_image:'与运行镜像一致', archived_v2_signed:'历史 v2 签名入口', archived_synthetic:'历史模拟测试', runtime_unverified:'镜像身份待核', image_mismatch:'运行镜像与实测镜像不同',
  excluded:'筛选未通过', unselected:'未获分配', previous_weights_revalidated:'重新校验沿用旧配比', not_recorded:'未记录',
  revalidate_previous:'校验上次配比', n_minus_one:'单故障方案', iterate:'继续迭代', converged:'收敛', infeasible:'无可行解', no_candidates:'无候选',
  serving:'正常派单', failover:'单故障接管', halted:'暂停新首派', expired:'策略已到期', health_unavailable:'健康状态待核',
  native_mismatch:'原生配置未对齐', unavailable:'观测不可用', ok:'已核验', stale:'观测已过期', partial:'部分记录', unknown:'待核验',
  invalid:'记录无效', missing:'缺少记录', scope_mismatch:'范围不符', source_unavailable:'上游数据源不可用', configured:'已读取配置',
  full_public_search:'全市场公开搜索', provisioned_only:'已绑定商户逐项核验', archived:'历史快照',
  primary:'主用', standby:'备用', gold:'金牌', silver:'银牌', bronze:'铜牌', certified:'已认证', none:'未获认证', unverified:'认证待核',
  cooldown_or_open:'渠道冷却或熔断', not_provisioned:'尚未绑定', no_local_slo_evidence:'本地首字样本不足',
  missing_recent_success:'近期成功样本不足', unavailable_or_identity:'不可用或身份不符', protocol_unverified:'协议待核',
  badge_below_floor:'认证未达下限', unsupported_price:'计价不适用', market_ttft_missing_or_slow:'市场首字缺失或超时',
  last_success_stale:'成功记录过期', thin_or_missing_window:'窗口样本不足', billing_attribution_conflict:'账单归属冲突',
  local_deadline_or_completion_below_floor:'本地交付下界未达标', no_feasible_allocation:'当前挂牌无法满足采购约束',
  stopped_policy:'策略暂停', policy_expired:'策略已到期', policy_not_yet_active:'策略未生效', multiple_failure_domains:'多个故障域同时失效',
  native_commit_mismatch:'原生回读与发布版本不一致', rate:'有观测值', zero:'记录为零', no_calls:'无调用',
  success:'成功', response_failed:'响应失败', incomplete:'未完成', upstream_abort:'上游中止', upstream_error:'上游错误',
  transport_error:'传输错误', client_abort:'客户端中止', verified:'已核账', a6_settlement_unconfirmed:'等待结算',
  a6_log_missing:'缺少 A6 账本', native_usage_missing:'原生用量待入账', channel_mismatch:'渠道不符', fallback:'发生兜底',
  fallback_unknown:'兜底状态待核', native_account_mismatch:'原生账号不符', new:'新首派', affinity:'会话续接',
  incremental:'增量账单', exported_detail:'导出明细', representative_only:'代表记录', pin_no_pool:'固定渠道', explicit_flag:'显式标志',
  native_inventory:'原生账号清单', a6_pins:'A6 渠道绑定', native_usage:'原生用量', a6_billing:'A6 账本', native_ops:'原生运行记录',
  telemetry:'观测窗口', a6_public_market:'A6 行情', market_bid_journal:'行情归档', native_prepublication_audit:'发布前回读',
  health_inputs:'健康输入', native_health_errors:'原生健康错误', publish_policy:'策略生成', native_publication:'原生发布',
  inventory:'绑定清单', native:'原生账号', policy:'采购策略', health:'健康租约', history:'发布历史', scores:'经济评分', edge:'派单明细',
  receipts:'账单回执', pressure:'压力报告', quote_and_workload:'挂牌价格与工作负载', observed_input_tokens:'本地用量',
  workload_assumption:'工作负载假设', verified_success_bill_ratio:'已核成功账单校准', complete_standardized_attempt_bills:'完整标准化账单均值',
  optimized:'新求解方案', previous_feasible_within_hysteresis:'沿用近期可行方案', current:'当前', fresh:'新鲜', historical:'历史快照',
}
export function label(v: unknown) {return typeof v === 'string' && v ? translations[v] || v : '待核验'}
export function stateTone(s: unknown): 'success'|'warning'|'danger'|'info' {
  if (['serving','ok','verified','success'].includes(String(s))) return 'success'
  if (['halted','invalid','native_mismatch','expired'].includes(String(s))) return 'danger'
  return ['degraded','failover','partial','stale','health_unavailable','scope_mismatch'].includes(String(s)) ? 'warning' : 'info'
}
