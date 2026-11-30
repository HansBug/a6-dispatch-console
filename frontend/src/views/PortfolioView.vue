<script setup lang="ts">
import { canEdit } from '../control'
import { computed, ref } from 'vue'
import Card from 'primevue/card'
import SelectButton from 'primevue/selectbutton'
import { Activity, ArrowUpRight, Cable, CircleDollarSign, Layers3, Radar, RadioTower } from '@lucide/vue'
import type { Registry } from '../portfolioSchema'
import { identity, currentMarket, poolName, totalKnown } from '../modelDisplay'
import { modelHref } from '../navigation'
import { finite, fraction, numberText, seconds, timeText, usd } from '../presentation'
import PoolCard from '../components/PoolCard.vue'
import SignalTile from '../components/SignalTile.vue'
const props = defineProps<{ registry: Registry }>()
const models = computed(() => props.registry.models),
  enrolled = computed(() => models.value.filter((m) => m.group_id != null && m.native_status !== 'not_onboarded'))
const spend = computed(() => totalKnown(enrolled.value.map((m) => m.settled_amount_usd)))
const calls = computed(() => totalKnown(enrolled.value.map((m) => m.dispatched)))
const listingTotal = computed(() => totalKnown(models.value.map((m) => m.exact_listings)))
const view = ref('latency')
const views = [
  { label: '首字时间', value: 'latency' },
  { label: '输入价格', value: 'price' },
  { label: '成功率', value: 'success' },
  { label: '缓存指标', value: 'cache' },
]
const bars = computed(() =>
  models.value.map((m) => {
    const s = m.market_signals
    const value =
      view.value === 'latency'
        ? s?.median_p50_ttft_ms
        : view.value === 'price'
          ? s?.lowest_input_usd_per_million
          : view.value === 'success'
            ? s?.median_success_rate_24h
            : s?.median_cache_index
    const label =
      view.value === 'latency' ? seconds(value) : view.value === 'price' ? usd(value, 5) : fraction(value)
    return { m, value, label, theme: identity(m.model, m.vendor ?? m.provider) }
  }),
)
const max = computed(() =>
  ['success', 'cache'].includes(view.value)
    ? 1
    : Math.max(0, ...bars.value.map((r) => (finite(r.value) ? r.value : 0))),
)
</script>
<template>
  <div class="workspace-stack">
    <div class="signal-strip">
      <SignalTile
        tone="indigo"
        label="原生服务模型"
        :value="numberText(models.filter((m) => m.exposure ? m.exposure.effective === true : ['serving','degraded'].includes(m.native_status ?? '')).length)"
        :unit="'/ ' + models.length"
        :note="'已登记 ' + models.length + ' 个独立型号'"
        :icon="Layers3"
      /><SignalTile
        tone="blue"
        label="公开市场挂牌"
        :value="numberText(listingTotal.total)"
        unit="条"
        :note="listingTotal.count + ' 个型号提供精确挂牌数'"
        :icon="Radar"
      /><SignalTile
        tone="teal"
        label="实测派单"
        :value="numberText(calls.total)"
        unit="笔"
        :note="'本窗口 · ' + calls.count + ' 个有记录的原生池'"
        :icon="Activity"
      /><SignalTile
        tone="amber"
        label="已对账 A6 采购费"
        :value="usd(spend.total)"
        :note="'原生范围 · ' + spend.count + ' 个有账本的模型'"
        :icon="CircleDollarSign"
      />
    </div>
    <section>
      <div class="workspace-section-heading">
        <div>
          <h2>模型工作台</h2>
          <p>按精确型号查看挂牌、采购决策与真实用量</p>
        </div>
        <div class="workbench-nav-title"><span class="count-stamp">{{ models.length }} 个型号</span><a v-if="canEdit && models.length" class="tiny-link" href="#models/new">添加模型</a></div>
      </div>
      <div v-if="models.length === 0" class="honest-empty">
        <h3>还没有登记模型</h3>
        <p>{{ canEdit ? '使用公开挂牌中的精确型号添加首个模型，查看商户和预计采购比例。' : '登记后的模型和采购方案会显示在这里。' }}</p>
        <a v-if="canEdit" class="tiny-link" href="#models/new">添加模型</a>
      </div>
      <div v-else class="pool-grid"><PoolCard v-for="m in models" :key="m.model" :item="m" /></div>
    </section>
    <div class="portfolio-bottom">
      <Card class="surface-card"
        ><template #title
          ><div class="small-section-head">
            <div>
              <h2>市场信号对照</h2>
              <p>
                {{
                  view === 'latency'
                    ? '各模型挂牌首字 P50 的中位数'
                    : view === 'price'
                      ? '可核验的最低输入价，单位 USD / 百万 token'
                      : view === 'success'
                        ? '各挂牌 24 小时成功率的中位数'
                        : '有披露值的挂牌缓存指标中位数'
                }}
              </p>
            </div>
            <Activity class="panel-icon" /></div></template
        ><template #content
          ><SelectButton
            v-model="view"
            :options="views"
            option-label="label"
            option-value="value"
            :allow-empty="false"
            aria-label="比较市场指标"
            class="small-segments"
          />
          <div class="comparison-bars">
            <a
              v-for="r in bars"
              :key="r.m.model"
              :href="modelHref(r.m.model, 'market')"
              :class="'model-' + r.theme.color"
              ><span>{{ poolName(r.m) }}</span>
              <div>
                <i
                  :style="{
                    width: r.value != null && max > 0 ? Math.min(100, (r.value / max) * 100) + '%' : '0%',
                  }"
                ></i>
              </div>
              <b>{{ r.label }}</b></a
            >
          </div></template
        ></Card
      >
      <Card class="surface-card"
        ><template #title
          ><div class="small-section-head">
            <div>
              <h2>行情采集状态</h2>
              <p>各模型独立采样时间 · 北京时间</p>
            </div>
            <RadioTower class="panel-icon" /></div></template
        ><template #content
          ><div class="coverage-rows">
            <a v-for="m in models" :key="m.model" :href="modelHref(m.model, 'market')"
              ><div class="pool-initial" :class="'model-' + identity(m.model, m.vendor ?? m.provider).color">
                <component :is="identity(m.model, m.vendor ?? m.provider).icon" :size="19" />
              </div>
              <div>
                <strong>{{ poolName(m) }}</strong
                ><small>{{ timeText(m.market_as_of, 'short') }}</small>
              </div>
              <span
                class="state-pill"
                :class="['采集正常', '已核验'].includes(currentMarket(m, registry.as_of)) ? 'good' : 'caution'"
                >{{ currentMarket(m, registry.as_of) }}</span
              ></a
            >
          </div></template
        ></Card
      >
    </div>
  </div>
</template>
