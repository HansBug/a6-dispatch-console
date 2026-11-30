<script lang="ts">
import type { Axis, Viewport } from '../marketSignals'
type ZoomMode = 'core' | 'all' | 'manual'
const zoomMemory = new Map<string, { mode: ZoomMode; view: Viewport }>()
const axisMemory = new Map<string, [Axis, Axis]>()
function remember<K, V>(store: Map<K, V>, key: K, value: V) {
  store.delete(key)
  store.set(key, value)
  if (store.size > 128) store.delete(store.keys().next().value!)
}
</script>

<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, shallowRef, watch } from 'vue'
import { init, use, type ECharts } from 'echarts/core'
import { CustomChart, type CustomSeriesOption } from 'echarts/charts'
import { DataZoomComponent, GridComponent, TooltipComponent, ToolboxComponent } from 'echarts/components'
import { CanvasRenderer } from 'echarts/renderers'
import {
  AXES,
  chartPoints,
  clampRange,
  distribution,
  formatSignal,
  insideCount,
  listingKey,
  windowLabel,
} from '../marketSignals'
import type { Dot, MarketListing, Range } from '../marketSignals'
import { fraction, numberText, sellerTitle, shortSeller, timeText, usd } from '../presentation'
import {
  areaDiameter,
  SCATTER_OPACITY,
  markLayout,
  unallocatedDiameter,
  type Allocation,
  type AllocationSnapshot,
  type Sizing,
} from '../marketAllocation'
import { merchantColorState, neutralColor, sellerColor } from '../merchantVisuals'

use([CustomChart, DataZoomComponent, GridComponent, TooltipComponent, ToolboxComponent, CanvasRenderer])
const props = defineProps<{
  model: string
  rows: MarketListing[]
  listings: MarketListing[]
  allocation: AllocationSnapshot
}>()
const emit = defineEmits<{ merchant: [id: number, listing: MarketListing] }>()
const axes = Object.keys(AXES) as Axis[]
const [initialX, initialY] = axisMemory.get(props.model) ?? ['input', 'latency']
const xAxis = ref<Axis>(initialX),
  yAxis = ref<Axis>(initialY)
const plot = computed(() => chartPoints(props.rows, xAxis.value, yAxis.value))
const node = ref<HTMLDivElement>(),
  chooser = ref<HTMLElement>()
const overlap = shallowRef<MarketListing[]>([])
const hovered = shallowRef<MarketListing | null>(null)
const range = shallowRef<Viewport | null>(null),
  mode = ref<ZoomMode>('core')
const displayed = computed(() => insideCount(plot.value.points, range.value ?? plot.value.core))
const visibleTies = computed(() => {
  const v = range.value ?? plot.value.core
  return plot.value.points.filter(
    (d) => d.rows.length > 1 && d.x >= v.x[0] && d.x <= v.x[1] && d.y >= v.y[0] && d.y <= v.y[1],
  )
})
const misses = computed(() => plot.value.missing.x + plot.value.missing.y + plot.value.missing.both)
const signatures = ['input', 'latency', 'availability', 'cache'] as const
const signals = computed(() =>
  signatures.map((axis) => {
    const d = distribution(props.rows, axis)
    return { axis, ...d, peak: Math.max(1, ...d.bins) }
  }),
)
const requestedMode = ref<Sizing>('target')
const sizing = computed<Sizing>(() => {
  if (requestedMode.value === 'new' && props.allocation.newTotal !== null) return 'new'
  if (requestedMode.value === 'count' && props.allocation.countTotal !== null) return 'count'
  if (requestedMode.value === 'spend' && props.allocation.spendTotal !== null) return 'spend'
  return 'target'
})
const modes = computed(() => [
  {
    key: 'target' as const,
    label: props.allocation.kind === 'watch' ? '模拟采购配比' : '生效采购配比',
    enabled: true,
  },
  ...(props.allocation.kind === 'native'
    ? [
        { key: 'new' as const, label: '实测新首派', enabled: props.allocation.newTotal !== null },
        { key: 'count' as const, label: '已结算笔数', enabled: props.allocation.countTotal !== null },
        { key: 'spend' as const, label: '已核采购金额', enabled: props.allocation.spendTotal !== null },
      ]
    : []),
])
const zeroDiameter = computed(() => unallocatedDiameter(props.allocation, sizing.value))
const marks = computed(() => markLayout(plot.value.points, props.allocation, sizing.value))
const availableListings = computed(() => new Map(props.listings.map((r) => [listingKey(r), r])))
const coordinates = computed(
  () => new Map(plot.value.points.flatMap((d) => d.rows.map((row) => [listingKey(row), d] as const))),
)
const maxShare = computed(() =>
  Math.max(0, ...[...props.allocation.entries.values()].map((e) => e.share ?? 0)),
)
const legend = computed(() =>
  [...props.allocation.entries.values()]
    .filter(
      (e) =>
        e.status === 'primary' ||
        e.status === 'standby' ||
        (sizing.value === 'new' && (e.newCount ?? 0) > 0) ||
        (sizing.value === 'count' && (e.count ?? 0) > 0) ||
        (sizing.value === 'spend' && (e.spend ?? 0) > 0),
    )
    .sort(
      (a, b) =>
        (b.share ?? 0) - (a.share ?? 0) ||
        (b.count ?? 0) - (a.count ?? 0) ||
        a.supplier_id - b.supplier_id ||
        a.listing_id - b.listing_id,
    ),
)
const unitTotal = computed(() =>
  sizing.value === 'count'
    ? props.allocation.countTotal
    : sizing.value === 'new'
      ? props.allocation.newTotal
    : sizing.value === 'spend'
      ? props.allocation.spendTotal
      : 1,
)
const sizeExamples = computed(() => {
  const total = unitTotal.value
  if (total === null || total <= 0 || (sizing.value === 'target' && !props.allocation.targetAvailable))
    return []
  const values =
    sizing.value === 'target'
      ? [0.1, 0.25, 0.35]
      : sizing.value === 'spend'
        ? [total * 0.1, total * 0.25, total * 0.5]
        : [
            ...new Set([
              Math.max(1, Math.round(total * 0.1)),
              Math.max(1, Math.round(total * 0.25)),
              Math.max(1, Math.round(total * 0.5)),
            ]),
          ]
  return values.map((value) => ({
    label:
      sizing.value === 'target'
        ? fraction(value)
        : sizing.value === 'count' || sizing.value === 'new'
          ? numberText(value) + ' 笔'
          : usd(value),
    diameter: areaDiameter(value / total),
  }))
})
function statusText(e?: Allocation) {
  if (e?.status === 'primary') return e.share === maxShare.value ? '主用 · 份额最高' : '主用'
  if (e?.status === 'standby') return '备用'
  if (e?.status === 'draining') return '仅续接已有会话'
  if (e?.depleted) return '额度已用尽'
  if (e?.status === 'excluded') return '当前未入选'
  return e ? '当前状态待核' : '其他挂牌'
}
function amount(e?: Allocation) {
  if (sizing.value === 'target') return e?.share != null ? fraction(e.share) : '无当前份额'
  if (sizing.value === 'new') return e?.newCount != null ? numberText(e.newCount) + ' 笔' : '未观测'
  if (sizing.value === 'count') return e?.count != null ? numberText(e.count) + ' 笔' : '未归属'
  return e?.spend != null ? usd(e.spend) : '未归属'
}
function placement(e: Allocation) {
  const k = listingKey(e),
    d = coordinates.value.get(k),
    v = range.value
  if (!availableListings.value.has(k)) return '本次快照无挂牌'
  if (!d) return '缺坐标或已筛出'
  if (v && (d.x < v.x[0] || d.x > v.x[1] || d.y < v.y[0] || d.y > v.y[1])) return '范围外'
  return ''
}
function openEntry(e: Allocation) {
  const row = availableListings.value.get(listingKey(e))
  if (row) choose(row)
}
const key = () => JSON.stringify([props.model, xAxis.value, yAxis.value])
let chart: ECharts | undefined,
  size: ResizeObserver | undefined,
  writing = false
const ticks = new Intl.NumberFormat('zh-CN', { maximumSignificantDigits: 4 })
function tick(n: number) {
  return Math.abs(n) >= 1e6 ? String(Number(n.toPrecision(3)).toExponential()) : ticks.format(n)
}

function tooltip(r: MarketListing, d: Dot) {
  const entry = props.allocation.entries.get(listingKey(r)),
    title = String(sellerTitle(r)).replace(/[{}|]/g, ' ').slice(0, 65)
  const lines = [
    title + ' · ' + shortSeller(r.supplier_id) + ' / 渠道 ' + r.channel_id,
    '挂牌 ' + r.listing_id + ' · ' + statusText(entry),
    '气泡 ' + amount(entry) + ' · ' + modes.value.find((mode) => mode.key === sizing.value)?.label,
    '输入 ' + usd(r.prices?.input) + '  /  输出 ' + usd(r.prices?.output) + '  USD/百万',
    '首字 P50  ' + (r.p50_ttft_ms == null ? '无有效首字样本' : formatSignal(r.p50_ttft_ms / 1000, 'latency')),
    '最近 4h 成功 / 尝试  ' + windowLabel(r),
    '24h 市场缓存指标  ' + formatSignal(r.cache_index == null ? null : r.cache_index * 100, 'cache'),
    '估算采购费  ' + formatSignal(r.modeled_usd, 'modeled') + ' / 标准请求',
    '建模缓存读占比  ' +
      formatSignal(
        r.modeled_cached_input_fraction == null ? null : r.modeled_cached_input_fraction * 100,
        'cache',
      ),
    '本地已核单均实付  ' + formatSignal(r.settled_usd, 'settled') + ' / 笔',
  ]
  if (r.cost_without_market_cache_prior_usd != null)
    lines.push('移除市场缓存先验后的估算费  ' + usd(r.cost_without_market_cache_prior_usd))
  if (d.rows.length > 1) lines.push('此坐标有 ' + d.rows.length + ' 条挂牌，点击逐条选择')
  return lines.join('\n')
}
function applyView(v: Viewport, newMode: ZoomMode) {
  range.value = v
  mode.value = newMode
  remember(zoomMemory, key(), { mode: newMode, view: v })
}
function resolvedView() {
  const saved = zoomMemory.get(key()),
    p = plot.value
  if (saved?.mode === 'manual')
    return {
      mode: 'manual' as const,
      view: { x: clampRange(saved.view.x, p.full.x), y: clampRange(saved.view.y, p.full.y) },
    }
  return saved?.mode === 'all'
    ? { mode: 'all' as const, view: p.full }
    : { mode: 'core' as const, view: p.core }
}
function redraw() {
  if (!chart) return
  overlap.value = []
  hovered.value = null
  if (!plot.value.total) {
    chart.clear()
    range.value = null
    return
  }
  const p = plot.value,
    saved = resolvedView()
  applyView(saved.view, saved.mode)
  const axis = (a: Axis, limits: Range, dim: 'x' | 'y') => ({
    type: 'value',
    name: AXES[a].short + ' · ' + AXES[a].unit,
    min: limits[0],
    max: limits[1],
    scale: true,
    nameLocation: dim === 'x' ? 'middle' : 'end',
    nameGap: dim === 'x' ? 27 : 13,
    nameTextStyle: { color: '#465470', fontSize: 11, align: dim === 'x' ? 'center' : 'left' },
    splitNumber: dim === 'x' && node.value && node.value.clientWidth < 500 ? 4 : 5,
    axisLabel: { color: '#5a6680', fontSize: 10, hideOverlap: true, formatter: tick },
    axisLine: { show: true, onZero: false, lineStyle: { color: '#b7c2d8' } },
    axisTick: { show: false },
    splitLine: { lineStyle: { color: '#e8edf5', type: 'dashed' } },
  })
  const zoom = (dim: 'x' | 'y', type: 'inside' | 'slider') => {
    const limits = saved.view[dim]
    return {
      id: dim + '-' + type,
      type,
      [dim + 'AxisIndex']: 0,
      startValue: limits[0],
      endValue: limits[1],
      rangeMode: ['value', 'value'],
      filterMode: 'none',
      throttle: 30,
      zoomOnMouseWheel: true,
      moveOnMouseMove: true,
      moveOnMouseWheel: false,
      ...(type === 'slider'
        ? {
            showDetail: false,
            showDataShadow: false,
            borderColor: '#dbe2ef',
            backgroundColor: '#f4f6fb',
            fillerColor: 'rgba(83,95,192,.20)',
            handleStyle: { color: '#fff', borderColor: '#717fc2' },
            moveHandleSize: 0,
            brushSelect: false,
            ...(dim === 'x'
              ? { bottom: 4, height: 16, left: 52, right: 39 }
              : { right: 5, width: 15, top: 42, bottom: 70 }),
          }
        : {}),
    }
  }
  const groupBounds = new Map<Dot, { left: number; right: number; top: number; bottom: number }>()
  const bubbles = marks.value
  for (const m of bubbles) {
    const b = groupBounds.get(m.dot) ?? { left: 0, right: 0, top: 0, bottom: 0 },
      r = m.diameter / 2 + 1
    b.left = Math.min(b.left, m.dx - r)
    b.right = Math.max(b.right, m.dx + r)
    b.top = Math.min(b.top, m.dy - r)
    b.bottom = Math.max(b.bottom, m.dy + r)
    groupBounds.set(m.dot, b)
  }
  const draw: NonNullable<CustomSeriesOption['renderItem']> = (params, api) => {
    const m = bubbles[params.dataIndex]
    if (!m) return
    const grid = params.coordSys as { type: string; x: number; y: number; width: number; height: number }
    const [ax, ay] = api.coord([m.dot.x, m.dot.y])
    if (
      ax < grid.x - 0.01 ||
      ax > grid.x + grid.width + 0.01 ||
      ay < grid.y - 0.01 ||
      ay > grid.y + grid.height + 0.01
    )
      return
    const b = groupBounds.get(m.dot)!
    const x = Math.max(grid.x - b.left, Math.min(grid.x + grid.width - b.right, ax)) + m.dx
    const y = Math.max(grid.y - b.top, Math.min(grid.y + grid.height - b.bottom, ay)) + m.dy
    const r = m.diameter / 2
    return {
      type: 'circle',
      name: 'offer',
      z2: (m.fraction ?? 0) > 0 ? 6 : 3,
      emphasisDisabled: true,
      shape: { cx: x, cy: y, r },
      style: { fill: sellerColor(m.row.supplier_id), opacity: SCATTER_OPACITY },
    }
  }
  writing = true
  try {
    chart.setOption(
      {
        animation: false,
        grid: { left: 52, right: 39, top: 42, bottom: 70, outerBoundsMode: 'none' },
        textStyle: { fontFamily: 'Inter, Noto Sans CJK SC, Microsoft YaHei, sans-serif' },
        tooltip: {
          trigger: 'item',
          confine: true,
          renderMode: 'richText',
          backgroundColor: '#202c47',
          borderWidth: 0,
          textStyle: { color: '#fff', fontSize: 11, lineHeight: 19 },
          formatter: (v: { seriesId?: string; dataIndex: number }) => {
            const m = bubbles[v.dataIndex]
            return m ? tooltip(m.row, m.dot) : ''
          },
        },
        toolbox: {
          right: 31,
          top: 0,
          itemSize: 14,
          feature: {
            dataZoom: {
              xAxisIndex: 0,
              yAxisIndex: 0,
              filterMode: 'none',
              title: { zoom: '框选区域', back: '撤销框选' },
            },
          },
          iconStyle: { borderColor: '#5c6b88' },
        },
        xAxis: axis(xAxis.value, p.full.x, 'x'),
        yAxis: axis(yAxis.value, p.full.y, 'y'),
        dataZoom: [zoom('x', 'slider'), zoom('y', 'slider'), zoom('x', 'inside'), zoom('y', 'inside')],
        series: [
          {
            id: 'listings',
            type: 'custom',
            coordinateSystem: 'cartesian2d',
            encode: { x: 0, y: 1 },
            renderItem: draw,
            clip: true,
            progressive: 0,
            data: bubbles.map((m) => [m.dot.x, m.dot.y]),
          },
        ],
      },
      { notMerge: true, silent: true },
    )
  } finally {
    writing = false
  }
}
function readUserZoom() {
  if (!chart || writing || !plot.value.total) return
  type Zoom = { id?: string; startValue?: number; endValue?: number; start?: number; end?: number }
  const opts = chart.getOption().dataZoom as Zoom[]
  const extent = (dim: 'x' | 'y'): Range => {
    const z = opts.find((s) => s.id === dim + '-slider'),
      full = plot.value.full[dim]
    const from = (v: number | undefined, pc: number | undefined, defaultVal: number) =>
      Number.isFinite(v) ? v! : Number.isFinite(pc) ? full[0] + ((full[1] - full[0]) * pc!) / 100 : defaultVal
    return clampRange([from(z?.startValue, z?.start, full[0]), from(z?.endValue, z?.end, full[1])], full)
  }
  applyView({ x: extent('x'), y: extent('y') }, 'manual')
}
function moveTo(v: Viewport, newMode: ZoomMode) {
  if (!chart || !plot.value.total) return
  writing = true
  try {
    chart.dispatchAction(
      {
        type: 'dataZoom',
        batch: (['x', 'y'] as const).map((dim) => ({
          dataZoomId: dim + '-slider',
          startValue: v[dim][0],
          endValue: v[dim][1],
        })),
      },
      { silent: true },
    )
    applyView(v, newMode)
  } finally {
    writing = false
  }
}
function reset(to: 'core' | 'all') {
  moveTo(to === 'core' ? plot.value.core : plot.value.full, to)
}
function keyboard(e: KeyboardEvent) {
  const v = range.value
  if (
    !v ||
    !['+', '=', '-', 'ArrowLeft', 'ArrowRight', 'ArrowUp', 'ArrowDown', 'Home', 'End'].includes(e.key)
  )
    return
  e.preventDefault()
  if (e.key === 'Home' || e.key === 'End') {
    reset(e.key === 'Home' ? 'core' : 'all')
    return
  }
  const next = {} as Viewport
  for (const dim of ['x', 'y'] as const) {
    const [lo, hi] = v[dim],
      span = hi - lo
    const offset =
      (dim === 'x'
        ? e.key === 'ArrowRight'
          ? 1
          : e.key === 'ArrowLeft'
            ? -1
            : 0
        : e.key === 'ArrowUp'
          ? 1
          : e.key === 'ArrowDown'
            ? -1
            : 0) *
      span *
      0.18
    const grow = e.key === '-' ? span * 0.15 : e.key === '+' || e.key === '=' ? -span * 0.115 : 0
    next[dim] = clampRange([lo + offset - grow, hi + offset + grow], plot.value.full[dim])
  }
  moveTo(next, 'manual')
}
function choose(r: MarketListing) {
  overlap.value = []
  emit('merchant', r.supplier_id, r)
}
async function pick(selected: MarketListing[] | undefined) {
  if (!selected?.length) return
  if (selected.length === 1) {
    choose(selected[0])
    return
  }
  overlap.value = selected
  await nextTick()
  chooser.value?.querySelector<HTMLButtonElement>('button[data-member]')?.focus()
}
function closeChooser() {
  overlap.value = []
  node.value?.focus()
}
onMounted(() => {
  if (!node.value) return
  chart = init(node.value, undefined, { renderer: 'canvas' })
  chart.on('datazoom', readUserZoom)
  chart.on('mouseover', (p) => {
    if (p.seriesId === 'listings' && typeof p.dataIndex === 'number')
      hovered.value = marks.value[p.dataIndex]?.row ?? null
  })
  chart.on('mouseout', () => {
    hovered.value = null
  })
  chart.getZr().on('globalout', () => {
    hovered.value = null
  })
  chart.on('click', (p) => {
    if (typeof p.dataIndex !== 'number') return
    if (p.seriesId === 'listings') void pick(marks.value[p.dataIndex]?.dot.rows)
  })
  size = new ResizeObserver(() => chart?.resize())
  size.observe(node.value)
  redraw()
})
watch(
  () => props.model,
  (model) => {
    requestedMode.value = 'target'
    ;[xAxis.value, yAxis.value] = axisMemory.get(model) ?? ['input', 'latency']
  },
)
watch([xAxis, yAxis], ([x, y]) => remember(axisMemory, props.model, [x, y]))
watch(
  [() => props.model, () => props.rows, () => props.allocation, merchantColorState, sizing, xAxis, yAxis],
  redraw,
  { flush: 'post' },
)
onBeforeUnmount(() => {
  size?.disconnect()
  chart?.dispose()
  chart = undefined
})
</script>

<template>
  <section class="panel market-plot" aria-label="挂牌行情散点分析">
    <div class="market-signal-grid" aria-label="行情四项指标">
      <div v-for="s in signals" :key="s.axis" class="signal-cell">
        <span>{{ AXES[s.axis].label }}<template v-if="s.axis === 'input'"> · USD / 百万</template></span
        ><strong>{{ formatSignal(s.median, s.axis) }}</strong>
        <div class="signal-distribution" v-if="s.bins.length" aria-hidden="true">
          <i
            v-for="(n, i) in s.bins"
            :key="i"
            :style="{ height: n ? 4 + (20 * n) / s.peak + 'px' : '0' }"
          ></i>
        </div>
        <small>挂牌中位数 · {{ numberText(s.count) }} 条</small>
      </div>
    </div>
    <div class="scatter-intro">
      <div>
        <h2>挂牌分布</h2>
        <p>气泡面积与所选指标成正比。相同坐标的挂牌可逐项查看。</p>
      </div>
      <div class="range-buttons" aria-label="图表范围">
        <button type="button" :aria-pressed="mode === 'core'" :disabled="!plot.total" @click="reset('core')">
          核心范围</button
        ><button type="button" :aria-pressed="mode === 'all'" :disabled="!plot.total" @click="reset('all')">
          全量
        </button>
      </div>
    </div>
    <div class="scatter-toolbar">
      <label
        >横轴<select v-model="xAxis" aria-label="散点图横轴">
          <option v-for="a in axes" :key="a" :value="a" :disabled="a === yAxis">{{ AXES[a].label }}</option>
        </select></label
      >
      <label
        >纵轴<select v-model="yAxis" aria-label="散点图纵轴">
          <option v-for="a in axes" :key="a" :value="a" :disabled="a === xAxis">{{ AXES[a].label }}</option>
        </select></label
      >
      <div class="metric-selector" aria-label="气泡面积指标">
        <span>气泡面积</span>
        <button
          v-for="choice in modes"
          :key="choice.key"
          type="button"
          :aria-pressed="sizing === choice.key"
          :disabled="!choice.enabled"
          @click="requestedMode = choice.key"
        >
          {{ choice.label }}
        </button>
      </div>
    </div>
    <div class="sizing-source" aria-live="polite">
      <template v-if="sizing === 'target'">
        {{ allocation.targetReason
        }}<template v-if="allocation.targetAvailable"
          >。{{
            allocation.kind === 'watch'
              ? '面积取自当前可行的市场模拟采购方案。'
              : '面积按当前原生配置和健康读数投影首派目标。'
          }}</template
        >
      </template>
      <template v-else-if="sizing === 'new'">
        最近 {{ allocation.hours }} 小时原生新首派 <strong>{{ numberText(allocation.newTotal) }} 笔</strong>，截至
        {{ timeText(allocation.windowEnd, 'short') }}。面积按实测首派笔数占比显示。
      </template>
      <template v-else>
        最近 {{ allocation.hours }} 小时已匹配 A6 账单合计
        <strong>{{
          sizing === 'count' ? numberText(allocation.countTotal) + ' 笔' : usd(allocation.spendTotal)
        }}</strong
        >，截至 {{ timeText(allocation.windowEnd, 'short') }}。<template v-if="allocation.partial"
          >窗口尚未完全对账。</template
        >
      </template>
    </div>
    <div v-if="legend.length" class="merchant-legend" aria-label="商户分配与采购图例">
      <button
        v-for="e in legend"
        :key="listingKey(e)"
        type="button"
        :disabled="!availableListings.has(listingKey(e))"
        @click="openEntry(e)"
        :title="statusText(e) + ' · 渠道 ' + e.channel_id + ' · 挂牌 ' + e.listing_id"
        :data-seller="e.supplier_id"
        :data-listing="e.listing_id"
        :data-status="e.status"
      >
        <i
          class="identity"
          aria-hidden="true"
          :style="{ backgroundColor: sellerColor(e.supplier_id), opacity: SCATTER_OPACITY }"
        ></i>
        <span
          ><b>{{ shortSeller(e.supplier_id) }}</b> <strong>{{ amount(e) }}</strong>
          <small
            >{{ statusText(e)
            }}<template v-if="sizing !== 'target' && e.share !== null"> · {{ fraction(e.share) }}</template
            ><template v-if="placement(e)"> · {{ placement(e) }}</template></small
          >
        </span>
      </button>
    </div>
    <div class="bubble-key" aria-label="气泡面积图例">
      <div v-if="sizeExamples.length" class="size-samples">
        <span v-for="e in sizeExamples" :key="e.label"
          ><i
            :style="{
              width: e.diameter + 'px',
              height: e.diameter + 'px',
              backgroundColor: neutralColor(),
              opacity: SCATTER_OPACITY,
            }"
          ></i
          >{{ e.label }}</span
        >
      </div>
      <span class="point-note"
        ><i
          class="scatter-zero-mark"
          :style="{
            backgroundColor: neutralColor(),
            opacity: SCATTER_OPACITY,
            width: zeroDiameter + 'px',
            height: zeroDiameter + 'px',
          }"
        ></i
        >{{ sizing === 'target' ? '零份额或未分配' : '零值或未归属' }}</span
      >
    </div>
    <div class="scatter-holder">
      <div
        ref="node"
        class="interactive-scatter"
        tabindex="0"
        role="group"
        aria-label="交互散点图。加减号缩放，方向键平移，Home 切到核心范围，End 显示全量。下表可逐条打开商户。"
        @keydown="keyboard"
      ></div>
      <p v-if="!plot.total" class="scatter-empty">当前筛选中没有同时披露两个坐标指标的挂牌。</p>
    </div>
    <output v-if="hovered && !overlap.length" class="point-hint" aria-label="当前挂牌"
      >{{ shortSeller(hovered.supplier_id) }} · 挂牌 {{ hovered.listing_id }} ·
      {{ amount(allocation.entries.get(listingKey(hovered))) }}</output
    >
    <details v-if="visibleTies.length" class="coincident-index">
      <summary>同坐标挂牌 · 视窗内 {{ visibleTies.length }} 组</summary>
      <div>
        <button
          v-for="d in visibleTies"
          :key="d.x + '/' + d.y"
          type="button"
          :data-members="d.rows.map((row) => row.listing_id).join(',')"
          @click="pick(d.rows)"
        >
          {{ formatSignal(d.x, xAxis) }} / {{ formatSignal(d.y, yAxis) }} · {{ d.rows.length }} 条
        </button>
      </div>
    </details>
    <div
      v-if="overlap.length"
      ref="chooser"
      class="overlap-list"
      aria-live="polite"
      aria-label="选择同坐标挂牌"
      @keydown.esc="closeChooser"
    >
      <div>
        <strong>此坐标有 {{ numberText(overlap.length) }} 条挂牌</strong
        ><button type="button" @click="closeChooser">关闭</button>
      </div>
      <button v-for="r in overlap" :key="listingKey(r)" type="button" data-member @click="choose(r)">
        {{ sellerTitle(r) }} · 渠道 {{ r.channel_id }} · 挂牌 {{ r.listing_id }}
      </button>
    </div>
    <div class="scatter-readout" aria-live="polite" aria-atomic="true">
      <strong>视窗内 {{ numberText(displayed) }} 条</strong
      ><span>范围外 {{ numberText(plot.total - displayed) }} 条</span
      ><span>缺坐标 {{ numberText(misses) }} 条</span>
    </div>
    <output v-if="range" class="axis-text" aria-label="当前坐标范围"
      >横轴 {{ formatSignal(range.x[0], xAxis) }} 至 {{ formatSignal(range.x[1], xAxis) }}，纵轴
      {{ formatSignal(range.y[0], yAxis) }} 至 {{ formatSignal(range.y[1], yAxis) }}</output
    >
    <div class="scatter-notes">
      <span v-if="misses"
        >仅缺横轴 {{ plot.missing.x }} · 仅缺纵轴 {{ plot.missing.y }} · 双轴均缺
        {{ plot.missing.both }}。缺坐标挂牌保留在下表。</span
      >
      <span v-if="xAxis === 'cache' || yAxis === 'cache' || xAxis === 'modeled' || yAxis === 'modeled'"
        >市场缓存指标来自 A6 的 24
        小时摘要。标准请求估算费使用建模缓存读占比、报价及工作负载，单均实付来自本地已核账单。</span
      >
      <span
        >同坐标的半透明圆叠加显示，点击可逐条选择挂牌。全局入选商户沿用登记色，其他商户为中性色。滚轮或双指缩放，拖动平移，右上角可框选。</span
      >
    </div>
  </section>
</template>

<style scoped>
.market-plot {
  overflow: hidden;
  color: var(--ink, #1b2941);
}
.market-signal-grid {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  border-bottom: 1px solid var(--line, #dde4ed);
}
.signal-cell {
  padding: 17px 20px;
  position: relative;
  min-width: 0;
}
.signal-cell + .signal-cell {
  border-left: 1px solid var(--line, #dde4ed);
}
.signal-cell > span,
.signal-cell small,
.scatter-intro p,
.scatter-notes,
.scatter-toolbar label,
.scatter-key,
.scatter-readout {
  color: var(--muted, #58667d);
  font-size: 12px;
}
.signal-cell strong {
  display: block;
  font-size: clamp(17px, 2.2vw, 27px);
  line-height: 1.45;
  font-variant-numeric: tabular-nums;
  color: var(--ink, #1b2941);
}
.signal-distribution {
  height: 25px;
  display: flex;
  align-items: end;
  gap: 2px;
  margin: 4px 0;
}
.signal-distribution i {
  display: block;
  background: #667ac0;
  max-width: 10px;
  flex: 1;
  border-radius: 2px 2px 0 0;
}
.scatter-intro,
.scatter-toolbar,
.scatter-readout {
  display: flex;
  align-items: center;
  gap: 12px;
  flex-wrap: wrap;
}
.scatter-intro {
  padding: 20px 20px 8px;
  justify-content: space-between;
}
.scatter-intro h2,
.scatter-intro p {
  margin: 0;
}
.scatter-intro h2 {
  font-size: 19px;
}
.scatter-intro p {
  margin-top: 4px;
}
.range-buttons {
  display: flex;
  border: 1px solid #cbd2e4;
  border-radius: 7px;
  overflow: hidden;
}
.range-buttons button,
.overlap-list button {
  cursor: pointer;
  font: inherit;
  font-size: 12px;
  color: #34415a;
  background: #fff;
  border: 0;
  padding: 7px 13px;
}
.range-buttons button[aria-pressed='true'] {
  background: #484996;
  color: white;
}
.range-buttons button:disabled {
  opacity: 0.5;
  cursor: default;
}
.scatter-toolbar {
  padding: 5px 20px 2px;
}
.scatter-toolbar label {
  display: flex;
  gap: 6px;
  align-items: center;
}
.scatter-toolbar select {
  font: inherit;
  color: var(--ink, #25334b);
  border: 1px solid #cad3e2;
  background: #fff;
  border-radius: 6px;
  padding: 6px 7px;
  max-width: 185px;
}

.metric-selector,
.bubble-key,
.size-samples,
.point-note,
.merchant-legend {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
}
.metric-selector {
  gap: 2px;
  margin-left: auto;
  color: var(--muted, #58667d);
  font-size: 12px;
}
.metric-selector > span {
  margin-right: 5px;
}
.metric-selector button {
  font: inherit;
  color: #47536b;
  background: white;
  border: 1px solid #cbd3e2;
  border-radius: 5px;
  cursor: pointer;
  padding: 5px 8px;
}
.metric-selector button[aria-pressed='true'] {
  font-weight: 650;
  color: #383987;
  background: #eeedfa;
  border-color: #acaad6;
}
.metric-selector button:disabled {
  color: #808b9b;
  border-color: #e5e8ef;
  cursor: default;
}
.sizing-source,
.bubble-key {
  padding: 6px 20px 0;
  color: var(--muted, #58667d);
  font-size: 12px;
}
.sizing-source {
  margin: 4px 0;
  line-height: 1.5;
}
.sizing-source strong {
  color: var(--ink, #25334b);
  font-variant-numeric: tabular-nums;
}
.merchant-legend {
  padding: 2px 20px;
  gap: 5px;
}
.merchant-legend button {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  cursor: pointer;
  border: 1px solid var(--line, #dde4ed);
  border-radius: 6px;
  background: #fff;
  padding: 5px 7px;
  text-align: left;
  color: var(--ink, #26344a);
  font: inherit;
  font-size: 12px;
  line-height: 1.25;
}
.merchant-legend button:hover,
.merchant-legend button:focus-visible {
  border-color: var(--accent, #4b50ac);
}
.merchant-legend button:disabled {
  cursor: default;
}
.merchant-legend strong {
  font-variant-numeric: tabular-nums;
}
.merchant-legend small {
  display: block;
  color: var(--muted, #58667d);
  font-weight: 400;
  font-size: 10.5px;
}
.identity {
  display: inline-block;
  flex: none;
  width: 11px;
  height: 11px;
  border-radius: 50%;
}
.bubble-key {
  gap: 15px;
  color: var(--muted, #58667d);
  font-size: 11px;
}
.size-samples,
.point-note {
  gap: 11px;
}
.size-samples span,
.point-note span {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  white-space: nowrap;
}
.size-samples i,
.scatter-zero-mark {
  border-radius: 50%;
  display: inline-block;
  flex: none;
}
.point-note {
  display: inline-flex;
  align-items: center;
  gap: 4px;
}
.scatter-zero-mark {
  width: 6px;
  height: 6px;
}
.point-hint {
  display: block;
  margin: 3px 20px;
  color: var(--muted, #58667d);
  font-size: 12px;
}
.coincident-index {
  margin: 5px 20px;
  color: var(--muted, #58667d);
  font-size: 12px;
}
.coincident-index summary {
  cursor: pointer;
}
.coincident-index > div {
  display: flex;
  flex-wrap: wrap;
  gap: 5px;
  max-height: 110px;
  overflow: auto;
  margin-top: 6px;
}
.coincident-index button {
  border: 1px solid var(--line, #dbe2ef);
  border-radius: 4px;
  cursor: pointer;
  background: white;
  color: var(--ink, #25334b);
  font: inherit;
  padding: 3px 7px;
}
.scatter-holder {
  position: relative;
  margin: 4px 16px 0 12px;
}
.interactive-scatter {
  width: 100%;
  height: 442px;
  outline-offset: -2px;
  touch-action: none;
}
.interactive-scatter:focus-visible,
.market-plot button:focus-visible,
.market-plot select:focus-visible {
  outline: 2px solid #434bb2;
}
.axis-text {
  position: absolute;
  clip-path: inset(50%);
  width: 1px;
  height: 1px;
  overflow: hidden;
  white-space: nowrap;
}
.scatter-empty {
  position: absolute;
  inset: 0;
  display: grid;
  place-content: center;
  text-align: center;
  pointer-events: none;
  font-size: 13px;
  color: var(--muted, #56657d);
}
.scatter-readout {
  padding: 12px 20px 2px;
  font-variant-numeric: tabular-nums;
}
.scatter-readout strong {
  color: var(--ink, #25334b);
}
.scatter-notes {
  padding: 1px 20px 15px;
  line-height: 1.7;
}
.scatter-notes span {
  display: block;
}
.overlap-list {
  margin: 8px 20px 0;
  padding: 10px;
  background: #f5f6fc;
  border: 1px solid #d4daeb;
  border-radius: 7px;
  max-height: 160px;
  overflow: auto;
}
.overlap-list > div {
  display: flex;
  align-items: center;
  justify-content: space-between;
  font-size: 13px;
}
.overlap-list > button {
  margin: 3px;
  border: 1px solid #c7ccdc;
  border-radius: 4px;
}
@media (max-width: 700px) {
  .market-signal-grid {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
  .signal-cell {
    padding: 11px 14px;
  }
  .signal-cell:nth-child(3) {
    border-left: 0;
  }
  .signal-cell:nth-child(n + 3) {
    border-top: 1px solid var(--line, #dde4ed);
  }
  .scatter-intro,
  .scatter-toolbar {
    padding-inline: 14px;
  }
  .metric-selector {
    margin-left: 0;
  }
  .interactive-scatter {
    height: 330px;
  }
  .scatter-holder {
    margin-inline: 2px 5px;
  }
  .scatter-toolbar {
    gap: 7px;
  }
  .scatter-toolbar select {
    max-width: 145px;
  }
  .scatter-readout,
  .scatter-notes {
    padding-inline: 14px;
  }
}
</style>
