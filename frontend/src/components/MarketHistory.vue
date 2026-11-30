<script setup lang="ts">
import { computed, ref } from 'vue'
import Card from 'primevue/card'
import SelectButton from 'primevue/selectbutton'
import { ArrowUpRight } from '@lucide/vue'
import type { PoolDetail, PoolSummary } from '../portfolioSchema'
import { attr, finite, numberText, officialUrl, timeText, usd } from '../presentation'
import {
  historicSeries,
  historicValue,
  historyMetrics,
  historyPoints,
  vendorModelUrl,
  type HistoryMetric,
} from '../marketHistory'
import ChartCanvas from './ChartCanvas.vue'

const props = defineProps<{ detail: PoolDetail | null; summary: PoolSummary }>()
const metricOptions = [...historyMetrics]
const key = ref<HistoryMetric>('min_input_usd_per_m')
const metric = computed(() => historyMetrics.find((m) => m.key === key.value) ?? historyMetrics[0])
const points = computed(() => historyPoints(props.detail?.market?.history))
const source = computed(() => props.detail?.market?.source)
const catalog = computed(() => attr(source.value, 'catalog'))
const urls = computed(() =>
  [
    { label: '厂商型号文档', url: vendorModelUrl(attr(source.value, 'official_url')) },
    { label: 'A6 价格区间', url: officialUrl(attr(attr(catalog.value, 'price_range'), 'source_url')) },
    { label: 'A6 行情原始数据', url: officialUrl(attr(source.value, 'market_url')) },
  ].filter((r) => r.url),
)
const current = computed(() =>
  historicSeries(props.detail?.market?.history, points.value, key.value, props.summary.interval_seconds),
)
const valid = computed(() => current.value.filter((p) => p[1] != null).length)
function display(value: unknown, k: HistoryMetric) {
  if (!finite(value)) return '—'
  if (k === 'min_input_usd_per_m') return usd(value, 5)
  return numberText(value, 2) + (k === 'median_ttft_ms' ? ' 秒' : '%')
}
const options = computed(() => ({
  color: [metric.value.color],
  grid: { top: 15, left: 8, right: 24, bottom: 10, containLabel: true },
  xAxis: {
    type: 'time',
    axisLabel: { hideOverlap: true, formatter: (v: number) => timeText(v, 'clock').slice(0, 5) },
    splitNumber: 5,
    axisLine: { lineStyle: { color: '#c4cedc' } },
  },
  yAxis: {
    type: 'value',
    scale: true,
    splitNumber: 3,
    axisLabel: { formatter: (v: number) => display(v, key.value) },
    splitLine: { lineStyle: { color: '#e4e8ef', type: 'dashed' } },
  },
  tooltip: {
    trigger: 'axis',
    renderMode: 'richText',
    confine: true,
    valueFormatter: (v: unknown) => display(v, key.value),
  },
  series: [
    {
      name: metric.value.label,
      type: 'line',
      data: current.value,
      connectNull: false,
      showSymbol: true,
      symbolSize: points.value.length < 30 ? 6 : 3,
      lineStyle: { width: 2 },
      areaStyle: { opacity: 0.05 },
    },
  ],
}))
</script>

<template>
  <Card class="surface-card market-history">
    <template #title>
      <div class="small-section-head">
        <div>
          <h2>市场采样趋势</h2>
          <p>所选 {{ detail?.hours ?? '—' }} 小时 · 按独立行情时间记录，可用挂牌的价格与服务指标</p>
        </div>
        <SelectButton
          v-model="key"
          :options="metricOptions"
          option-label="label"
          option-value="key"
          :allow-empty="false"
          aria-label="市场历史指标"
          class="small-segments"
        />
      </div>
    </template>
    <template #content>
      <div class="history-status">
        <span>{{ metric.label }} · {{ metric.unit }}</span
        ><span>{{ valid }} 个有效观测 / {{ points.length }} 次采样</span>
      </div>
      <ChartCanvas
        v-if="valid"
        class="historic-plot"
        :options="options"
        :description="'市场' + metric.label + '变化，原始数值与采集时间见下方采样明细'"
      />
      <p v-else class="empty">本窗口尚无该指标的独立采样。</p>
      <details v-if="points.length" class="disclosure">
        <summary>查看 {{ points.length }} 次独立采样</summary>
        <div class="table-scroll">
          <table>
            <thead>
              <tr>
                <th>行情时间 · 北京时间</th>
                <th>挂牌 / 商户</th>
                <th>可用挂牌</th>
                <th v-for="item in historyMetrics" :key="item.key">{{ item.label }}</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="p in [...points].reverse()" :key="p.at">
                <td>{{ timeText(p.at) }}</td>
                <td>{{ numberText(p.row.exact_listings) }} / {{ numberText(p.row.suppliers) }}</td>
                <td>{{ numberText(attr(p.row.summary, 'available_listings')) }}</td>
                <td v-for="item in historyMetrics" :key="item.key">
                  {{ display(historicValue(p.row, item.key), item.key) }}
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </details>
      <div class="history-links">
        <span v-if="detail?.market?.last_attempt_at"
          >最近采集尝试 {{ timeText(detail.market.last_attempt_at, 'short') }}</span
        >
        <span v-if="detail?.market?.expires_at">快照有效至 {{ timeText(detail.market.expires_at, 'short') }}</span>
        <a v-for="link in urls" :key="link.label" :href="link.url!" target="_blank" rel="noopener noreferrer"
          >{{ link.label }} <ArrowUpRight :size="12"
        /></a>
      </div>
    </template>
  </Card>
</template>
