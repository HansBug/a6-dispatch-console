<script setup lang="ts">
import SellerMark from '../components/SellerMark.vue'
import SupplierWeights from '../components/SupplierWeights.vue'
import { sellerTitle } from '../presentation'
import { computed, ref, watch } from 'vue'
import { ElButton } from 'element-plus/es/components/button/index'
import { ElOption, ElSelect } from 'element-plus/es/components/select/index'
import { ElTag } from 'element-plus/es/components/tag/index'
import { attr, finite, fraction, label, numberText, pct, records, seconds, shortSeller, timeText, usd, yes } from '../presentation'
import type { Insights, Overview } from '../schema'
import Formula from '../components/Formula.vue'
import ScenarioPanel from '../components/ScenarioPanel.vue'
const props=defineProps<{data:Overview;insights:Insights|null;focusId:number|null}>()
const emit=defineEmits<{merchant:[id:number]}>()
const chosen=ref<number|null>(null)
watch(()=>props.focusId,v=>{if(v!=null)chosen.value=v},{immediate:true})
const decision=computed(()=>props.insights?.decision)
const accounts=computed(()=>[...(decision.value?.accounts??[])].sort((a,b)=>(b.share??-1)-(a.share??-1)||a.supplier_id-b.supplier_id))
const account=computed(()=>accounts.value.find(a=>a.supplier_id===chosen.value)??accounts.value[0])
const e=computed(()=>account.value?.economics), p=computed(()=>decision.value?.policy), metrics=computed(()=>decision.value?.metrics)
const solver=computed(()=>attr(decision.value,'solver')), rounds=computed(()=>records(attr(solver.value,'steps')))
const sensitivity=computed(()=>attr(solver.value,'sensitivity'))
const constraints=computed(()=>records(decision.value?.constraints))
const procurement = computed(() => props.data.procurement)
const priceWatch = computed(() => procurement.value?.price_watch)
const workload = computed(() => attr(solver.value, 'workload'))
const quote=computed(()=>account.value?.prices)
const formula={
 market:String.raw`L(k,n)=\frac{\hat p+z^2/(2n)-z\sqrt{\hat p(1-\hat p)/n+z^2/(4n^2)}}{1+z^2/n},\quad \hat p=k/n`,
 local:String.raw`q=\frac{a\bar p+k_{c}}{a+n_{c}},\quad s=\frac{a\bar p+k_{t}}{a+n_{t}},\quad p_i=\min(q,s)`,
 quote:String.raw`B_i=I[(1-h-w)P_i+hP_r+wP_w]+O P_o`,
 charge:String.raw`c_i=B_i\,F_i\,[q+\alpha(1-q)]`,
 objective:String.raw`\min_{x}\ \frac{\sum_i x_i c_i+\eta\sum_i x_i T_i}{\sum_i x_i p_i},\qquad \sum_i x_i=1`,
}
const modelQuote=computed(()=>{
  const h=e.value?.input_token_read_fraction, w=p.value?.cache_write_fraction, inp=p.value?.input_million, out=p.value?.output_million
  const ip=quote.value?.input,op=quote.value?.output
  if(!finite(h)||!finite(w)||!finite(inp)||!finite(out)||!finite(ip)||!finite(op))return []
  return [['普通输入',inp*(1-h-w)*ip],['缓存读取',inp*h*(quote.value?.cache_read??ip)],['缓存写入',inp*w*(quote.value?.cache_write??ip)],['输出',out*op]] as [string,number][]
})
function accountLabel(row:{supplier_id:number;supplier_name?:string|null}){const id=shortSeller(row.supplier_id),name=sellerTitle(row);return id===name?id:id+' · '+name}
function unit(v:unknown,u:unknown){return u==='fraction'?fraction(v):numberText(v,4)}
</script>
<template><div class="view-stack">
<section v-if="procurement?.profile === 'continuous'" class="panel">
  <div class="panel-heading"><div><h2>连续按量采购</h2><p>固定商户 Key 的用量统一记入 <a href="#ledger">A6 共享钱包</a>。采购回读 {{ timeText(procurement.as_of) }} · {{ label(procurement.read_status) }}</p></div></div>
  <div class="value-grid padded">
    <div><small>最近采购动作</small><b>{{ label(procurement.action) }}</b></div>
    <div><small>本轮计划 / 一般重算周期</small><b>{{ label(data.routing.continuity_state) }} / {{ numberText(procurement.poll_interval_seconds) }} 秒</b></div>
    <div><small>固定渠道调价轮询</small><b>{{ label(attr(priceWatch, 'status')) }} · {{ numberText(attr(priceWatch, 'interval_seconds')) }} 秒</b><span>{{ timeText(attr(priceWatch, 'as_of'), 'short') }}</span></div>
    <div><small>上次观测到报价或绑定变化</small><b>{{ timeText(attr(priceWatch, 'changed_at'), 'short') }}</b></div>
  </div>
  <div class="table-scroll"><table class="plain"><thead><tr><th>商户 / 固定渠道</th><th>首派目标 / 实测</th><th>报价接受</th><th>买方输入 / 输出价</th><th>Key 累计实耗</th><th>固定路由 / 回读时间</th></tr></thead>
    <tbody><tr v-for="m in data.merchants" :key="m.account_id">
      <td><button class="seller-btn" @click="emit('merchant',m.supplier_id)"><SellerMark :id="m.supplier_id"/>{{ shortSeller(m.supplier_id) }}</button> / #{{ m.channel_id }}</td>
      <td>{{ pct(m.effective_share) }} / {{ pct(m.observed_new_share) }}</td>
      <td>{{ yes(m.a6_quota?.auto_accept, '自动接受', '已关闭') }}<small v-if="finite(m.a6_quota?.auto_accept_bps)" class="cell-sub">最大涨幅 {{ pct(m.a6_quota.auto_accept_bps / 100) }}</small></td>
      <td v-if="m.a6_quota?.price?.pricing_unit === 'per_1m_tokens'">{{ usd(finite(m.a6_quota.price.price_micros.input_price_micros) ? m.a6_quota.price.price_micros.input_price_micros / 1e6 : null) }} / {{ usd(finite(m.a6_quota.price.price_micros.output_price_micros) ? m.a6_quota.price.price_micros.output_price_micros / 1e6 : null) }}<small class="cell-sub">USD / 百万 token</small></td>
      <td v-else>{{ m.a6_quota?.price?.charge_type === 'per_request' ? '按请求计价' : '—' }}</td>
      <td>{{ numberText(m.a6_quota?.used_units) }} 单位<small v-if="m.a6_quota?.unlimited_quota === true" class="cell-sub">按量 · 不限额</small></td>
      <td>{{ m.a6_quota?.read_status === 'ok' ? label(m.a6_quota.reason) : label(m.a6_quota?.read_status) }}<small class="cell-sub">{{ timeText(m.a6_quota?.verified_at, 'short') }}</small></td>
    </tr></tbody>
  </table></div>
</section>
<section v-if="workload" class="panel"><div class="panel-heading"><div><h2>本轮请求负载</h2><p>{{ label(attr(workload, 'source')) }} · {{ numberText(attr(workload, 'sample_requests')) }} 笔原生计量样本</p></div></div>
  <div class="value-grid padded"><div><small>输入 / 输出 token 每请求</small><b>{{ numberText(attr(workload, 'input_tokens_per_request'), 1) }} / {{ numberText(attr(workload, 'output_tokens_per_request'), 1) }}</b></div>
    <div><small>首字较慢线路的规划份额</small><b>{{ fraction(attr(solver, 'slow_share')) }}</b></div><div><small>组合质量目标最大缺口</small><b>{{ fraction(attr(solver, 'quality_shortfall')) }}</b></div></div>
</section>
<template v-if="decision"><section class="panel selection-panel"><div><h2>本次采购决策</h2><p>{{ timeText(decision.as_of) }} · {{ label(decision.scope) }} · {{ label(decision.status) }} · {{ label(decision.policy_source) }} · 版本 <code>{{ decision.revision||'—' }}</code></p></div><div class="filter-row"><el-select :model-value="account?.supplier_id" @update:model-value="v=>chosen=v" filterable aria-label="采购演算商户" class="wide-select"><template #label="{label,value}"><SellerMark :id="Number(value)"/>{{ label }}</template><el-option v-for="a in accounts" :key="a.listing_id" :value="a.supplier_id" :label="accountLabel(a)"><SellerMark :id="a.supplier_id"/>{{ accountLabel(a) }}</el-option></el-select><el-button v-if="account" @click="emit('merchant',account.supplier_id)">商户详情</el-button></div></section>
<div v-if="decision.revision!==data.routing.revision" class="notice">当前配置与评分快照来自不同版本，计算结果按上方评分版本展示。</div><div v-if="account" class="procurement-layout"><div class="calculation-steps">
<section class="panel step"><div class="step-title"><span>1</span><div><h2>挂牌与市场置信下界</h2><p><SellerMark :id="account.supplier_id"/>{{ shortSeller(account.supplier_id) }} · {{ account.channel_name||'渠道' }} #{{ account.channel_id }} · 挂牌 #{{ account.listing_id }}</p></div></div>
<div class="step-inner"><div class="tag-wrap"><el-tag disable-transitions type="info">{{ label(account.badge) }}</el-tag><span>保证金 {{ usd(account.bond_usd,2) }}</span><span>市场 P50 {{ seconds(account.p50_ttft_ms) }}</span></div>
<div class="table-scroll"><table class="plain"><thead><tr><th>连续四小时窗口</th><th>成功 / 样本</th><th>观测成功率</th><th>Wilson 下界</th></tr></thead><tbody><tr v-for="(v,i) in account.windows" :key="i"><td>{{ timeText(decision.windows?.[i]?.start,'short') }} – {{ timeText(decision.windows?.[i]?.end,'short') }}</td><td>{{ numberText(v.k) }} / {{ numberText(v.n) }}</td><td>{{ fraction(v.rate) }}</td><td>{{ fraction(v.wilson) }}</td></tr></tbody></table></div>
<details class="formula-details"><summary>展开单侧 95% Wilson 公式</summary><Formula :expression="formula.market" label="Wilson 置信下界"/><p>k 为成功数，n 为样本数，z 取 1.64485。</p></details></div></section>
<section class="panel step"><div class="step-title"><span>2</span><div><h2>合并本地交付证据</h2><p>以三个已完成四小时窗口的平均成功率为先验，分别估计完成与流式按时交付概率。</p></div></div>
<div class="step-inner"><Formula :expression="formula.local" label="完成与按时交付概率分别加权取最小"/><div class="value-grid"><div><small>市场均值 p̄ / 先验样本 a</small><b>{{ fraction(e?.market_mean) }} / {{ numberText(p?.local_prior_attempts) }}</b></div><div><small>本地成功 / 完成样本</small><b>{{ numberText(e?.local_successes) }} / {{ numberText(account.local_outcomes) }}</b></div><div><small>按时首字 / 流式样本</small><b>{{ numberText(e?.local_on_time) }} / {{ numberText(account.local_streams_judged) }}</b></div><div><small>完成概率 q / 流式概率 s</small><b>{{ fraction(e?.completion_probability) }} / {{ fraction(e?.stream_probability) }}</b></div></div>
<div class="result-strip"><span>估计交付概率 pᵢ</span><strong>{{ fraction(account.p_success) }}</strong><small>{{ yes(account.local_qualified,'本地样本充足','本地样本未达门槛') }}</small></div></div></section>
<section class="panel step"><div class="step-title"><span>3</span><div><h2>核算每次尝试的采购成本</h2><p>本轮按每请求 {{ numberText(finite(p?.input_million) ? p.input_million * 1e6 : null,1) }} 个输入 token、{{ numberText(finite(p?.output_million) ? p.output_million * 1e6 : null,1) }} 个输出 token 核价。</p></div></div>
<div class="step-inner"><Formula :expression="formula.quote" label="根据普通输入、缓存读写及输出价格计算工作负载成本"/><div class="value-grid"><div><small>输入价 Pᵢ / 输出价 Pₒ</small><b>{{ usd(quote?.input) }} / {{ usd(quote?.output) }}</b></div><div><small>缓存读取价 Pᵣ / 写入价 P𝓌</small><b>{{ usd(quote?.cache_read) }} / {{ usd(quote?.cache_write) }}</b></div><div><small>读取占比 h / 写入占比 w</small><b>{{ fraction(e?.input_token_read_fraction) }} / {{ fraction(p?.cache_write_fraction) }}</b></div><div><small>读取占比来源</small><b>{{ label(e?.cache_fraction_source) }}</b></div><div><small>缓存先验 / 本地样本权重</small><b>{{ fraction(e?.cache_prior_fraction) }} / {{ fraction(e?.cache_local_weight) }}</b></div><div><small>客观缓存占比（本地 token）</small><b>{{ fraction(e?.observed_cache_read_fraction) }}</b></div></div>
<div class="breakdown" v-if="modelQuote.length"><div v-for="[name,cost] in modelQuote" :key="name"><small>{{ name }}</small><b>{{ usd(cost) }}</b></div></div>
<p class="muted">缓存价格缺失时，求解器采用普通输入价格。市场缓存可复用比例与本地已缓存 token 共同决定读取先验，公开指标的时间范围为 24 小时。</p><Formula :expression="formula.charge" label="按账单校准系数与失败收费折算每次尝试的成本"/>
<dl class="facts"><div v-if="e?.modeled_cache_saving_usd!=null"><dt>按工作负载估计的缓存节省</dt><dd>{{ usd(e.modeled_cache_saving_usd) }}</dd></div><div><dt>标准负载挂牌成本 Bᵢ</dt><dd>{{ usd(e?.workload_cost_usd) }}</dd></div><div><dt>成功账单校准系数 Fᵢ</dt><dd>{{ e?.verified_success_price_factor==null?(e?.cost_source==='quote_and_workload'?'1 · 按挂牌估算':'—'):numberText(e.verified_success_price_factor,5) }}</dd></div><div><dt>失败收费比例 α / 折算乘数</dt><dd>{{ fraction(p?.failure_charge_fraction) }} / {{ numberText(e?.failure_charge_multiplier,5) }}</dd></div></dl>
<div class="result-strip"><span>每次尝试 cᵢ</span><strong>{{ usd(account.cost_per_attempt) }}</strong><small>{{ label(e?.cost_source) }}</small></div></div></section>
<section class="panel step"><div class="step-title"><span>4</span><div><h2>约束组合与分配结果</h2><p v-if="data.routing.continuity_first">先满足可承接量，再压低慢线路占比、质量缺口及单域集中度，最后比较每次交付的采购费与时延折算。</p><p v-else>在市场证据、容量与集中度约束下比较每次交付的采购费与时延折算。</p></div></div><div class="step-inner">
<Formula :expression="formula.objective" label="加权成本与时延折算之和除以加权交付概率"/><div class="value-grid"><div><small>商户可分配上限</small><b>{{ fraction(e?.effective_share_ceiling) }}</b></div><div><small>每小时容量 / 已分配</small><b>{{ numberText(account.capacity_per_hour,3) }} / {{ numberText(e?.assigned_attempts_per_hour,3) }}</b></div><div><small>规划首字 / 时延折算</small><b>{{ seconds(e?.planning_ttft_ms) }} / {{ usd(e?.latency_penalty_per_attempt_usd) }}</b></div><div><small>单位时延价值 η</small><b>{{ usd(p?.latency_value_usd_per_second) }} / 秒</b></div><div><small>该商户加权成本 xᵢcᵢ</small><b>{{ usd(e?.weighted_cost_usd) }}</b></div><div><small>该商户加权交付 xᵢpᵢ</small><b>{{ fraction(e?.weighted_delivery,3) }}</b></div></div><div class="result-strip"><span>本次决策份额</span><strong>{{ fraction(account.share) }}</strong><small>{{ label(account.role) }}</small></div>
<p v-if="Array.isArray(account.quality_exceptions) && account.quality_exceptions.length" class="notice compact">{{ account.quality_exceptions.map(label).join('、') }}</p><p v-if="account.exclusions?.length" class="notice compact">{{ account.exclusions.map(label).join('、') }}</p><ul v-if="Array.isArray(e?.reasons)" class="reasons"><li v-for="reason in e.reasons" :key="String(reason)">{{ reason }}</li></ul></div></section>
</div><aside class="procurement-aside"><section class="panel"><div class="panel-heading"><div><h2>组合结果</h2><p>本次决策的全池指标</p></div></div><div class="side-cost"><small>预期单次交付采购费</small><strong>{{ usd(metrics?.usd_per_expected_delivery) }}</strong></div><dl class="facts padded"><div><dt>含时延折算的交付目标</dt><dd>{{ usd(metrics?.objective_per_expected_delivery) }}</dd></div><div><dt>规划首字 / 时延折算</dt><dd>{{ seconds(metrics?.planning_ttft_ms) }} / {{ usd(metrics?.latency_penalty_per_attempt_usd) }}</dd></div><div><dt>加权尝试成本</dt><dd>{{ usd(metrics?.expected_cost_per_attempt_usd) }}</dd></div><div><dt>预测交付率</dt><dd>{{ fraction(metrics?.predicted_success) }}</dd></div><div><dt>最弱窗口下界</dt><dd>{{ fraction(metrics?.worst_market_lower) }}</dd></div><div><dt>最大单商户份额</dt><dd>{{ fraction(metrics?.max_supplier_share) }}</dd></div><div><dt>组合缓存指标</dt><dd>{{ fraction(metrics?.market_cache_index) }}</dd></div><div><dt>规划每小时采购费</dt><dd>{{ usd(metrics?.expected_cost_per_hour_usd) }}</dd></div><div><dt>规划每小时成功交付</dt><dd>{{ numberText(metrics?.expected_deliveries_per_hour,3) }} 次</dd></div><div><dt>可用候选</dt><dd>{{ numberText(data.routing.eligible_count) }}</dd></div></dl></section><section class="panel"><div class="panel-heading"><div><h2>策略参数</h2><p>决策快照中的门槛</p></div></div><dl class="facts padded"><div><dt>交付下界目标</dt><dd>{{ fraction(p?.target_success) }}</dd></div><div><dt>本版配置的单域上限</dt><dd>{{ fraction(p?.merchant_cap) }}</dd></div><div><dt>四小时最少样本</dt><dd>{{ numberText(p?.minimum_samples_per_4h) }}</dd></div><div><dt>市场首字上限</dt><dd>{{ seconds(p?.max_market_median_ttft_ms) }}</dd></div><div><dt>本地及时时限</dt><dd>{{ seconds(p?.local_first_token_limit_ms) }}</dd></div><div><dt>规划需求</dt><dd>{{ numberText(p?.forecast_attempts_per_hour) }} 次/h</dd></div></dl></section></aside></div>
<section v-if="constraints.length||rounds.length||solver" class="panel"><div class="panel-heading"><div><h2>求解记录与约束</h2><p>{{ label(attr(solver,'selection_mode')) }} · 切换方案最小节省 {{ fraction(attr(solver,'minimum_saving')) }} · 预测节约幅度 {{ fraction(attr(solver,'saving_fraction')) }}</p></div></div>
<details v-if="sensitivity" class="disclosure"><summary>重新求解的敏感性对照</summary><div class="table-scroll"><table class="plain"><thead><tr><th>计算条件</th><th>求解状态</th><th>预计采购费 / 交付</th><th>规划首字</th><th>目标 / 交付</th><th>候选商户份额</th></tr></thead><tbody><tr v-for="[k,name] in [['cash_only','单位时延价值 η = 0'],['no_market_cache_prior','市场缓存先验权重 = 0']]" :key="k"><td>{{ name }}</td><td>{{ label(attr(attr(sensitivity,k),'status')) }}</td><td>{{ usd(attr(attr(attr(sensitivity,k),'metrics'),'usd_per_expected_delivery')) }}</td><td>{{ seconds(attr(attr(attr(sensitivity,k),'metrics'),'planning_ttft_ms')) }}</td><td>{{ usd(attr(attr(attr(sensitivity,k),'metrics'),'objective_per_expected_delivery')) }}</td><td><SupplierWeights :rows="attr(attr(sensitivity,k),'accounts')"/></td></tr></tbody></table></div></details><details v-if="constraints.length" class="disclosure"><summary>组合约束明细（{{ constraints.length }} 项）</summary><div class="table-scroll"><table class="plain"><thead><tr><th>约束</th><th>组合实值</th><th>门槛</th><th>余量</th><th>判定</th></tr></thead><tbody><tr v-for="(c,i) in constraints" :key="i"><td>{{ c.label||c.key }}</td><td>{{ unit(c.actual,c.unit) }}</td><td>{{ c.op }} {{ unit(c.limit,c.unit) }}</td><td>{{ unit(c.slack,c.unit) }}</td><td>{{ c.passed===true?(c.binding?'已触边':'通过'):c.passed===false?'未通过':'待核验' }}</td></tr></tbody></table></div></details>
<details class="disclosure"><summary>优化器实际迭代（{{ rounds.length }} 条）</summary><div v-if="rounds.length" class="table-scroll"><table class="plain"><thead><tr><th>阶段 / 轮次</th><th>λ (USD)</th><th>现金分子</th><th>时延美元等值</th><th>目标分子</th><th>交付分母</th><th>残差 (USD)</th><th>状态</th></tr></thead><tbody><tr v-for="(step,i) in rounds" :key="i"><td>{{ step.stage==='primary'?'常态分配':label(step.stage) }} / {{ step.iteration }}</td><td>{{ usd(step.lambda_usd) }}</td><td>{{ usd(step.cash_numerator_usd) }}</td><td>{{ usd(step.latency_numerator_usd_equivalent) }}</td><td>{{ usd(step.numerator_usd) }}</td><td>{{ numberText(step.denominator,6) }}</td><td>{{ usd(step.residual_usd,9) }}</td><td>{{ label(step.status) }}</td></tr></tbody></table></div><p v-else class="muted">此版本未保存逐轮求解记录。</p></details></section></template>
<p v-else class="panel empty">等待带有时间戳的采购评分与求解记录</p><ScenarioPanel :data="data" :insights="insights"/>
</div></template>
