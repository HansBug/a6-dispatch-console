<script setup lang="ts">
import { computed } from 'vue'
import Card from 'primevue/card'
import { Activity, ArrowRight, Clock3, Coins, Database, Gauge, Layers3, RadioTower, Workflow } from '@lucide/vue'
import type { PoolDetail, PoolSummary } from '../portfolioSchema'
import { attr, finite, fraction, label, numberText, seconds, slotLimit, timeText, usd } from '../presentation'
import { currentMarket, nativeState, proto, scheduleState } from '../modelDisplay'
import { modelHref } from '../navigation'
import SignalTile from '../components/SignalTile.vue'
import AllocationChart from '../components/AllocationChart.vue'
import AccountTable from '../components/AccountTable.vue'
import MarketHistory from '../components/MarketHistory.vue'
import SellerMark from '../components/SellerMark.vue'
const props = defineProps<{ summary: PoolSummary; detail: PoolDetail | null }>()
const emit = defineEmits<{ merchant: [id: number] }>()
const depleted = computed(
  () =>
    props.detail?.overview?.merchants.filter(
      (m) => m.a6_quota?.unlimited_quota !== true && (
        (props.detail?.overview?.procurement?.profile !== 'continuous' && m.exclusion_reasons?.includes('a6_funding_depleted')) ||
        (m.a6_quota?.remaining_units != null && m.a6_quota.remaining_units <= 0)),
    ) ?? [],
)
const risk = computed(() => props.detail?.market?.analysis?.risk_comparison)
const s = computed(() => props.summary.market_signals),
  d = computed(() => props.detail?.overview),
  p = computed(() => props.detail?.market)
</script>
<template>
  <div class="workspace-stack">
    <div v-if="summary.enabled === false || summary.desired_enabled === false" class="notice">
      <strong>市场采样已暂停</strong
      ><span
        >最近一次公开快照 {{ timeText(summary.market_as_of) }} · 实际调度状态
        {{
          summary.schedule_status === 'paused'
            ? '已暂停'
            : summary.schedule_status === 'archived'
              ? '已归档'
              : '待回读'
        }}</span
      ><a class="tiny-link" href="#settings">查看采样计划 →</a>
    </div>
    <div class="signal-strip">
      <SignalTile
        tone="indigo"
        label="公开输入起价"
        :value="usd(s?.lowest_input_usd_per_million, 5)"
        :note="'输出起价 ' + usd(s?.lowest_output_usd_per_million, 5) + ' · 每百万 token'"
        :icon="Coins"
      /><SignalTile
        tone="blue"
        label="挂牌首字 P50 中位数"
        :value="seconds(s?.median_p50_ttft_ms)"
        :note="'本地首字 P50 ' + seconds(summary.p50_ttft_ms)"
        :icon="Clock3"
      /><SignalTile
        tone="teal"
        label="挂牌 24h 成功率中位数"
        :value="fraction(s?.median_success_rate_24h)"
        :note="'本地业务成功率 ' + fraction(summary.success_rate)"
        :icon="Gauge"
      /><SignalTile
        tone="amber"
        label="挂牌缓存指标中位数"
        :value="fraction(s?.median_cache_index)"
        :note="'本地缓存读取占比 ' + fraction(summary.cache_read_fraction)"
        :icon="Database"
      />
    </div>
    <div class="model-split">
      <Card class="surface-card"
        ><template #title
          ><div class="small-section-head">
            <div>
              <h2>模型供给与采样</h2>
              <p>{{ proto(summary.protocol) }} · {{ currentMarket(summary, detail?.as_of) }}</p>
            </div>
            <RadioTower class="panel-icon" /></div></template
        ><template #content
          ><div class="model-facts">
            <div>
              <span>精确挂牌 / 商户</span
              ><b>{{ numberText(summary.exact_listings) }} / {{ numberText(summary.listed_suppliers) }}</b>
            </div>
            <div>
              <span>可用挂牌 / 报价样本</span
              ><b>{{ numberText(s?.available_listings) }} / {{ numberText(s?.priced_listings) }}</b>
            </div>
            <div>
              <span>首字 / 成功率 / 缓存样本</span
              ><b
                >{{ numberText(s?.ttft_listings) }} / {{ numberText(s?.success_listings) }} /
                {{ numberText(s?.cache_listings) }}</b
              >
            </div>
            <div>
              <span>公开采样时间</span><b>{{ timeText(summary.market_as_of) }}</b>
            </div>
            <div v-if="summary.configuration_status">
              <span>目标计划 / 观察器回读</span
              ><b
                >{{ summary.desired_enabled === false ? '暂停' : '启用' }} ·
                {{ scheduleState(summary.schedule_status) }} · {{ scheduleState(summary.configuration_status) }}</b
              >
            </div>
          </div>
          <a class="card-next" :href="modelHref(summary.model, 'market')"
            >分析商户分布与公开报价 <ArrowRight :size="15" /></a></template
      ></Card>
      <Card class="surface-card"
        ><template #title
          ><div class="small-section-head">
            <div>
              <h2>原生服务与真实用量</h2>
              <p>{{ nativeState(summary.native_status) }} · 所选 {{ detail?.hours ?? '—' }} 小时</p>
            </div>
            <Workflow class="panel-icon" /></div></template
        ><template #content
          ><div class="model-facts">
            <div>
              <span>原生分组 / 渠道</span
              ><b
                >{{ summary.group_id != null ? '#' + summary.group_id : '—' }} /
                {{ summary.channel_id != null ? '#' + summary.channel_id : '—' }}</b
              >
            </div>
            <div>
              <span>实测派单 / 已核回执</span
              ><b>{{ numberText(summary.dispatched) }} / {{ numberText(summary.verified_receipts) }}</b>
            </div>
            <div>
              <span>已对账采购费</span><b>{{ usd(summary.settled_amount_usd) }}</b>
            </div>
            <div>
              <span>原生在途 / 配置上限</span
              ><b>{{ numberText(d?.stats.busy) }} / {{ slotLimit(d?.stats.slots, d?.stats.slots_unlimited) }}</b>
            </div>
          </div>
          <a class="card-next" :href="modelHref(summary.model, d ? 'usage' : 'procurement')"
            >{{ d ? '查看实测派单与结算' : '查看市场试算与接入状态' }} <ArrowRight :size="15" /></a></template
      ></Card>
    </div>
    <div
      v-if="finite(attr(risk, 'domain_shortfall')) && Number(attr(risk, 'domain_shortfall')) > 0"
      class="notice"
    >
      <strong>单故障覆盖不足</strong
      ><span
        >本轮有 {{ numberText(attr(risk, 'eligible_domains')) }} 个合格故障域，当前策略至少需要
        {{ numberText(attr(risk, 'minimum_domains')) }} 个。</span
      ><a class="tiny-link" :href="modelHref(summary.model, 'procurement')">查看故障域与风险试算 →</a>
    </div>
    <MarketHistory :detail="detail" :summary="summary" />
    <template v-if="d"
      ><div v-if="depleted.length" class="notice" role="status">
        <strong>商户采购额度耗尽</strong
        ><span v-for="m in depleted" :key="m.account_id"
          ><SellerMark :id="m.supplier_id"/>S{{ m.supplier_id }} · A6 剩余额度 {{ numberText(m.a6_quota?.remaining_units) }} 单位 · 当前首派
          {{ m.effective_share == null ? '待核' : numberText(m.effective_share, 2) + '%' }}</span
        ><a :href="modelHref(summary.model, 'procurement')" class="tiny-link">查看采购评估 →</a>
      </div>
      <div v-if="d.routing.serving !== true || ['failover','degraded'].includes(d.routing.state)" class="notice" role="status">
        <strong>{{ label(d.routing.state) }}</strong
        ><span>{{ label(d.routing.reason ?? d.routing.target_basis) }}
          <template v-if="d.routing.down?.length"> · 受影响 {{ d.routing.down.map(id => 'S' + id).join('、') }}</template></span>
      </div>
      <div class="model-split">
        <AllocationChart :data="d" @merchant="(id) => emit('merchant', id)" />
        <Card class="surface-card"
          ><template #title
            ><div class="small-section-head">
              <div>
                <h2>派单与策略版本</h2>
                <p>Sub2API 原生已发布配置</p>
              </div>
              <Activity class="panel-icon" /></div></template
          ><template #content
            ><div class="model-facts">
              <div>
                <span>运行状态</span><b>{{ label(d.routing.state) }}</b>
              </div>
              <div v-if="d.routing.continuity_first"><span>常态集中度 / 本版配置上限</span><b>{{ numberText(d.routing.normal_cap, 2) }}% / {{ numberText(d.routing.cap, 2) }}%</b></div>
              <div v-if="d.routing.continuity_first"><span>请求 / 可承接首派量</span><b>{{ numberText(d.routing.requested_forecast_per_hour, 2) }} / {{ numberText(d.routing.usable_forecast_per_hour, 2) }} 次/小时</b></div>
              <div>
                <span>本次原生回读</span><b>{{ timeText(d.routing.native_verified_at) }}</b>
              </div>
              <div>
                <span>当前策略版本</span><code>{{ d.routing.revision || '—' }}</code>
              </div>
              <div>
                <span>{{ d.routing.continuity_first ? '控制快照到期' : '策略有效至' }}</span><b>{{ timeText(d.routing.expires_at) }}<template v-if="d.routing.control_stale && d.routing.serving"> · 沿用原生配置</template></b>
              </div>
            </div>
            <a class="card-next" :href="modelHref(summary.model, 'native')"
              >检查原生配置与发布历史 <ArrowRight :size="15" /></a></template
        ></Card>
      </div>
      <AccountTable :data="d" :insights="detail?.insights" @merchant="(id) => emit('merchant', id)"
    /></template>
  </div>
</template>
