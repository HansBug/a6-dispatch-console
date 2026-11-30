<script setup lang="ts">
import SellerMark from './SellerMark.vue'
import { computed, ref, watch } from 'vue'
import Card from 'primevue/card'
import Select from 'primevue/select'
import type { PoolDetail } from '../portfolioSchema'
import {
  attr,
  finite,
  fraction,
  label,
  numberText,
  records,
  seconds,
  shortSeller,
  timeText,
  usd,
} from '../presentation'
import Formula from './Formula.vue'
const props = defineProps<{ detail: PoolDetail | null; focusListing?: number | null }>()
const listings = computed(() =>
  [...(props.detail?.market?.market?.listings ?? [])].sort(
    (a, b) =>
      (Array.isArray(a.exclusions) ? a.exclusions.length : 1) -
        (Array.isArray(b.exclusions) ? b.exclusions.length : 1) ||
      (finite(a.cost_per_attempt) ? a.cost_per_attempt : Infinity) -
        (finite(b.cost_per_attempt) ? b.cost_per_attempt : Infinity),
  ),
)
const chosen = ref<number | null>(null)
watch(
  () => props.focusListing,
  (id) => {
    if (id != null) chosen.value = id
  },
)
const row = computed(() => listings.value.find((r) => r.listing_id === chosen.value) ?? listings.value[0])
const choices = computed(() =>
  listings.value.map((r) => ({
    id: r.listing_id,
    sid:r.supplier_id,
    label: shortSeller(r.supplier_id) + ' · 渠道 ' + r.channel_id + ' · #' + r.listing_id,
  })),
)
const e = computed(() => row.value),
  policy = computed(() => props.detail?.market?.analysis?.policy)
const b = String.raw`B=I[(1-h-w)P_i+hP_r+wP_w]+O P_o`
const j = String.raw`J_i=(C_i+\eta T_i)/p_i`
function unit(k: string) {
  const v = attr(e.value?.price_micros, k)
  return finite(v) && e.value?.pricing_currency === 'USD' && e.value?.pricing_unit === 'per_1m_tokens'
    ? usd(v / 1e6)
    : '—'
}
function ratio(k: unknown, n: unknown) {
  return finite(k) && finite(n) && n > 0 ? fraction(k / n) : '—'
}
const individual = computed(() =>
  finite(e.value?.objective_per_attempt) && finite(e.value?.p_success) && e.value.p_success > 0
    ? e.value.objective_per_attempt / e.value.p_success
    : null,
)
</script>
<template>
  <Card v-if="e" class="surface-card"
    ><template #title
      ><div class="small-section-head">
        <div>
          <h2>逐挂牌成本演算</h2>
          <p>先看价格与缓存输入，再核对成功窗口、时延折算和准入结论。</p>
        </div>
        <Select
          :model-value="e.listing_id"
          @update:model-value="(v) => (chosen = v)"
          :options="choices"
          filter
          option-label="label"
          option-value="id"
          aria-label="选择试算挂牌"
          class="candidate-select">
          <template #value><SellerMark :id="e.supplier_id"/>{{ shortSeller(e.supplier_id) }} · 渠道 {{ e.channel_id }} · #{{ e.listing_id }}</template>
          <template #option="{option}"><SellerMark :id="option.sid"/>{{ option.label }}</template>
        </Select></div></template
    ><template #content>
      <div class="candidate-steps">
        <div>
          <span>报价与缓存</span>
          <h3>标准工作负载</h3>
          <Formula :expression="b" label="根据输入、输出和缓存价计算标准负载" />
          <dl class="facts">
            <div>
              <dt>输入 / 输出 USD/百万</dt>
              <dd>{{ unit('input_price_micros') }} / {{ unit('output_price_micros') }}</dd>
            </div>
            <div>
              <dt>缓存读取 / 写入 USD/百万</dt>
              <dd>{{ unit('cache_read_price_micros') }} / {{ unit('cache_write_price_micros') }}</dd>
            </div>
            <div>
              <dt>输入 / 输出百万 token</dt>
              <dd>
                {{ numberText(attr(policy, 'input_million'), 4) }} /
                {{ numberText(attr(policy, 'output_million'), 4) }}
              </dd>
            </div>
            <div>
              <dt>公开 24h 缓存指标 / 规划读占比</dt>
              <dd>
                {{ fraction(e.cache_hit_state === 'zero' ? 0 : e.cache_index) }} /
                {{ fraction(e.input_token_read_fraction) }}
              </dd>
            </div>
            <div>
              <dt>缓存来源</dt>
              <dd>{{ label(e.cache_fraction_source) }}</dd>
            </div>
            <div>
              <dt>标准负载成本</dt>
              <dd>{{ usd(e.workload_cost_usd ?? attr(e.audit, 'workload_cost_usd')) }}</dd>
            </div>
          </dl>
        </div>
        <div>
          <span>交付与时延</span>
          <h3>每次预期交付</h3>
          <Formula :expression="j" label="商户每次尝试成本加上时延折算，再除以成功概率" />
          <dl class="facts">
            <div>
              <dt>交付概率 / 置信下界</dt>
              <dd>{{ fraction(e.p_success) }} / {{ fraction(e.local_lower) }}</dd>
            </div>
            <div>
              <dt>每次尝试现金成本</dt>
              <dd>{{ usd(e.cost_per_attempt) }}</dd>
            </div>
            <div>
              <dt>挂牌首字 / 规划首字</dt>
              <dd>
                {{ seconds(finite(e.p50_ttft_ms) && e.p50_ttft_ms > 0 ? e.p50_ttft_ms : null) }} /
                {{ seconds(e.planning_ttft_ms) }}
              </dd>
            </div>
            <div>
              <dt>单次时延等值 / 含时延目标</dt>
              <dd>{{ usd(e.latency_penalty_per_attempt_usd) }} / {{ usd(individual) }}</dd>
            </div>
            <div>
              <dt>容量 / 小时</dt>
              <dd>{{ numberText(e.capacity_per_hour, 3) }}</dd>
            </div>
            <div>
              <dt>准入</dt>
              <dd>
                {{
                  Array.isArray(e.exclusions)
                    ? e.exclusions.length
                      ? e.exclusions.map(label).join('、')
                      : '通过候选筛选'
                    : '待核验'
                }}
              </dd>
            </div>
          </dl>
        </div>
      </div>
      <details v-if="records(e.windows).length" class="disclosure">
        <summary>三个已完成四小时窗口的证据</summary>
        <div class="table-scroll">
          <table>
            <thead>
              <tr>
                <th>市场窗口 · 北京时间</th>
                <th>成功 / 样本</th>
                <th>成功率</th>
                <th>记录覆盖</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="(r, i) in records(e.windows)" :key="i">
                <td>{{ timeText(r.start, 'short') }} – {{ timeText(r.end, 'short') }}</td>
                <td>{{ numberText(r.k) }} / {{ numberText(r.n) }}</td>
                <td>{{ ratio(r.k, r.n) }}</td>
                <td>{{ r.complete === true ? '完整' : r.complete === false ? '缺失' : '待核' }}</td>
              </tr>
            </tbody>
          </table>
        </div>
      </details>
    </template></Card
  >
</template>
