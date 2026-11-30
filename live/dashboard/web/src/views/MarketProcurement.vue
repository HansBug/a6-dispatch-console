<script setup lang="ts">
import SellerMark from '../components/SellerMark.vue'
import SupplierWeights from '../components/SupplierWeights.vue'
import { computed, ref } from 'vue'
import { nativeState } from '../modelDisplay'
import Card from 'primevue/card'
import Select from 'primevue/select'
import { Clock3, Coins, Gauge, SlidersHorizontal } from '@lucide/vue'
import type { PoolDetail, PoolSummary } from '../portfolioSchema'
import {
  attr,
  entries,
  finite,
  fraction,
  label,
  numberText,
  records,
  seconds,
  shortSeller,
  textValue,
  timeText,
  usd,
} from '../presentation'
import SignalTile from '../components/SignalTile.vue'
import Formula from '../components/Formula.vue'
import CandidateCalculation from '../components/CandidateCalculation.vue'
const props = defineProps<{ summary: PoolSummary; detail: PoolDetail | null }>()
const a = computed(() => props.detail?.market?.analysis),
  policy = computed(() => a.value?.policy),
  metrics = computed(() => a.value?.metrics)
const qualified = computed(() => records(props.detail?.market?.procurement?.candidates))
const picked = ref<number | null>(null)
function chooseListing(id: unknown) {
  if (finite(id)) {
    picked.value = id
    document.getElementById('candidate-calculation')?.scrollIntoView({ block: 'start' })
  }
}
const scored = computed(() => records(a.value?.accounts))
const risk = computed(() => a.value?.risk_comparison),
  risks = computed(() => records(attr(risk.value, 'rows')))
const trace = computed(() => a.value?.trace)
const rounds = computed(() => records(attr(trace.value, 'steps')))
const sensitivity = computed(() => a.value?.sensitivity ?? attr(trace.value, 'sensitivity'))
const scenarios = computed(() => entries(a.value?.failovers))
const choice = ref('base')
const weights = computed(() => {
  if (choice.value === 'base')
    return scored.value.map((r) => ({ sid: r.supplier_id, weight: r.share, role: r.role }))
  const backup = scenarios.value.find(([k]) => k === choice.value)?.[1]
  return entries(attr(backup, 'weights') ?? backup)
    .map(([sid, w]) => ({ sid: Number(sid), weight: w, role: null }))
    .filter((x) => finite(x.weight))
})
const expression = String.raw`J(x)=\frac{\sum_i x_i C_i+\eta\sum_i x_i T_i}{\sum_i x_i p_i}`
</script>
<template>
  <div class="workspace-stack">
    <div class="notice">
      <strong>市场试算</strong
      ><span
        >{{ summary.model }} 的候选份额来自公开观测。原生服务状态为{{
          nativeState(summary.native_status)
        }}。</span
      >
    </div>
    <div class="signal-strip">
      <SignalTile
        tone="indigo"
        label="标准负载 / 成功交付"
        :value="usd(attr(metrics, 'usd_per_expected_delivery'))"
        note="模型估计采购成本 · USD"
        :icon="Coins"
      /><SignalTile
        tone="blue"
        label="规划首字时间"
        :value="seconds(attr(metrics, 'planning_ttft_ms'))"
        note="按候选份额加权的时间代理"
        :icon="Clock3"
      /><SignalTile
        tone="teal"
        label="组合预计成功率"
        :value="fraction(attr(metrics, 'predicted_success'))"
        :note="'符合准入 ' + numberText(a?.eligible) + ' 个候选'"
        :icon="Gauge"
      /><SignalTile
        tone="amber"
        label="效用折算 / 成功交付"
        :value="usd(attr(metrics, 'objective_per_expected_delivery'))"
        note="采购成本与时延的美元等值"
        :icon="SlidersHorizontal"
      />
    </div>
    <Card class="surface-card"
      ><template #title
        ><div class="small-section-head">
          <div>
            <h2>采购目标与约束</h2>
            <p>公开市场采样 {{ timeText(detail?.market?.observed_at) }}</p>
          </div>
          <span class="state-pill" :class="a?.feasible === true ? 'good' : 'caution'">{{
            a?.feasible === true ? '有可行试算' : a?.feasible === false ? '当前无可行解' : '待求解'
          }}</span>
        </div></template
      ><template #content
        ><Formula :expression="expression" label="组合采购成本加上时延折算再除以预计成功交付量" />
        <div class="parameter-grid">
          <div>
            <small>单位时延价值 η</small><b>{{ usd(attr(policy, 'latency_value_usd_per_second')) }} / 秒</b>
          </div>
          <div>
            <small>成功率下界目标</small><b>{{ fraction(attr(policy, 'target_success')) }}</b>
          </div>
          <div>
            <small>商户份额上限</small><b>{{ fraction(attr(policy, 'merchant_cap')) }}</b>
          </div>
          <div>
            <small>市场缓存可复用比例</small><b>{{ fraction(attr(policy, 'market_cache_reusable_fraction')) }}</b>
          </div>
        </div>
        <p v-if="a?.reason" class="muted">{{ label(a.reason) }}</p></template
      ></Card
    >
    <Card v-if="qualified.length" class="surface-card"
      ><template #title
        ><div class="small-section-head">
          <div>
            <h2>合格采购候选</h2>
            <p>本轮通过挂牌筛选的候选 · 全池约束和单故障覆盖另行求解</p>
          </div>
        </div></template
      ><template #content
        ><div class="table-scroll">
          <table>
            <thead>
              <tr>
                <th>商户 / 挂牌</th>
                <th>尝试采购费 · USD</th>
                <th>预计交付率</th>
                <th>挂牌首字 P50</th>
                <th>容量 / 小时</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="c in qualified" :key="String(c.listing_id)">
                <td>
                  <button type="button" class="seller-btn" @click="chooseListing(c.listing_id)">
                    <SellerMark :id="c.supplier_id" />{{ shortSeller(c.supplier_id) }} · #{{ c.listing_id }}
                  </button>
                </td>
                <td>{{ usd(c.cost_per_attempt) }}</td>
                <td>{{ fraction(c.p_success) }}</td>
                <td>{{ seconds(finite(c.p50_ttft_ms) && c.p50_ttft_ms > 0 ? c.p50_ttft_ms : null) }}</td>
                <td>{{ numberText(c.capacity_per_hour, 2) }}</td>
              </tr>
            </tbody>
          </table>
        </div></template
      ></Card
    >
    <CandidateCalculation id="candidate-calculation" :detail="detail" :focus-listing="picked" /><Card
      class="surface-card"
      v-if="risk"
      ><template #title
        ><div class="small-section-head">
          <div>
            <h2>故障域可行性</h2>
            <p>按本轮合格候选与单商户上限计算单故障覆盖</p>
          </div>
        </div></template
      ><template #content
        ><div class="parameter-grid">
          <div>
            <small>合格故障域</small><b>{{ numberText(attr(risk, 'eligible_domains')) }}</b>
          </div>
          <div>
            <small>所需故障域</small><b>{{ numberText(attr(risk, 'minimum_domains')) }}</b>
          </div>
          <div>
            <small>故障域缺口</small><b>{{ numberText(attr(risk, 'domain_shortfall')) }}</b>
          </div>
          <div>
            <small>损失一域后所需份额上限</small><b>{{ fraction(attr(risk, 'required_cap_if_one_lost')) }}</b>
          </div>
        </div>
        <details v-if="risks.length" class="disclosure">
          <summary>比较 {{ risks.length }} 组风险条件</summary>
          <div class="table-scroll">
            <table>
              <thead>
                <tr>
                  <th>测试条件</th>
                  <th>单故障</th>
                  <th>份额上限</th>
                  <th>可行性</th>
                  <th>每小时需求</th>
                  <th>预期成本 / 交付</th>
                  <th>规划首字</th>
                  <th>条件份额</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="(r, i) in risks" :key="i">
                  <td>{{ label(r.label) }}</td>
                  <td>{{ r.n_minus_one ? '要求' : '不要求' }}</td>
                  <td>{{ fraction(r.merchant_cap) }}</td>
                  <td>{{ r.feasible === true ? '可行' : r.feasible === false ? '不可行' : '待核' }}</td>
                  <td>{{ numberText(r.forecast_per_hour) }}</td>
                  <td>{{ usd(r.usd_per_expected_delivery) }}</td>
                  <td>{{ seconds(r.expected_ttft_ms) }}</td>
                  <td>
                    <SupplierWeights :rows="r.weights"/>
                  </td>
                </tr>
              </tbody>
            </table>
          </div>
        </details></template
      ></Card
    >
    <Card class="surface-card"
      ><template #title
        ><div class="small-section-head">
          <div>
            <h2>候选商户与停供预案</h2>
            <p>常态与故障场景都使用本次市场试算的条件</p>
          </div>
          <Select
            v-model="choice"
            aria-label="市场故障场景"
            :options="[
              { label: '常态试算', value: 'base' },
              ...scenarios.map(([k]) => ({ label: shortSeller(k) + ' 停供', value: k })),
            ]"
            option-label="label"
            option-value="value">
            <template #value><SellerMark v-if="choice!=='base'" :id="Number(choice)"/>{{choice==='base'?'常态试算':shortSeller(choice)+' 停供'}}</template>
            <template #option="{option}"><SellerMark v-if="option.value!=='base'" :id="Number(option.value)"/>{{option.label}}</template>
          </Select></div></template
      ><template #content
        ><div v-if="weights.length" class="table-scroll">
          <table>
            <thead>
              <tr>
                <th>商户</th>
                <th>试算份额</th>
                <th>角色</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="r in weights" :key="String(r.sid)">
                <td><SellerMark :id="r.sid" />{{ shortSeller(r.sid) }}</td>
                <td>{{ fraction(r.weight) }}</td>
                <td>{{ r.role === 'primary' ? '主用' : r.role === 'standby' ? '备用' : '—' }}</td>
              </tr>
            </tbody>
          </table>
        </div>
        <p v-else class="empty">本轮尚无可展示的可行配比。</p></template
      ></Card
    >
    <Card class="surface-card" v-if="sensitivity || rounds.length"
      ><template #title><h2>重新求解的敏感性对照</h2></template
      ><template #content
        ><div class="table-scroll">
          <table>
            <thead>
              <tr>
                <th>计算条件</th>
                <th>状态</th>
                <th>预计交付成本</th>
                <th>规划首字</th>
                <th>成本与时延目标</th>
              </tr>
            </thead>
            <tbody>
              <tr
                v-for="[k, title] in [
                  ['cash_only', '时延价值 η = 0'],
                  ['no_market_cache_prior', '市场缓存先验权重 = 0'],
                ]"
                :key="k"
              >
                <td>{{ title }}</td>
                <td>{{ label(attr(attr(sensitivity, k), 'status')) }}</td>
                <td>{{ usd(attr(attr(attr(sensitivity, k), 'metrics'), 'usd_per_expected_delivery')) }}</td>
                <td>{{ seconds(attr(attr(attr(sensitivity, k), 'metrics'), 'planning_ttft_ms')) }}</td>
                <td>{{ usd(attr(attr(attr(sensitivity, k), 'metrics'), 'objective_per_expected_delivery')) }}</td>
              </tr>
            </tbody>
          </table>
        </div>
        <details v-if="rounds.length" class="disclosure">
          <summary>查看 {{ rounds.length }} 条求解步骤</summary>
          <div class="table-scroll">
            <table>
              <thead>
                <tr>
                  <th>阶段</th>
                  <th>轮次</th>
                  <th>成本分子</th>
                  <th>时延折算</th>
                  <th>交付分母</th>
                  <th>目标</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="(r, i) in rounds" :key="i">
                  <td>{{ r.stage }}</td>
                  <td>{{ r.iteration }}</td>
                  <td>{{ usd(r.cash_numerator_usd) }}</td>
                  <td>{{ usd(r.latency_numerator_usd_equivalent) }}</td>
                  <td>{{ numberText(r.denominator, 6) }}</td>
                  <td>{{ usd(r.objective_usd) }}</td>
                </tr>
              </tbody>
            </table>
          </div>
        </details></template
      ></Card
    >
  </div>
</template>
