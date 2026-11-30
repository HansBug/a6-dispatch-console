<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import Card from 'primevue/card'
import Select from 'primevue/select'
import {
  ArrowUpRight,
  Boxes,
  Clock3,
  Coins,
  Gauge,
  Layers3,
  ReceiptText,
  ShieldCheck,
  WalletCards,
} from '@lucide/vue'
import type { PoolDetail, Registry } from '../portfolioSchema'
import { attr, finite, label, nativeLink, numberText, slotLimit, timeText, usd } from '../presentation'
import { currentMarket, identity, nativeState, poolName, totalKnown } from '../modelDisplay'
import { modelHref } from '../navigation'
import SignalTile from '../components/SignalTile.vue'
import PressureView from './PressureView.vue'
const props = defineProps<{ registry: Registry; details: Map<string, PoolDetail>; section: string }>()
const served = computed(() =>
  props.registry.models.filter((m) => m.group_id != null && m.native_status !== 'not_onboarded'),
)
const overviews = computed(() => served.value.map((m) => ({ m, d: props.details.get(m.model)?.overview })))
const selected = ref(''),
  pool = computed(() => overviews.value.find((r) => r.m.model === selected.value) ?? overviews.value[0])
const budget = computed(() => props.registry.global?.budget)
const procurement = computed(() => props.registry.global?.procurement)
const continuous = computed(() => attr(procurement.value, 'profile') === 'continuous' || attr(budget.value, 'profile') === 'continuous')
const a6Budget = computed(() => attr(props.registry.global?.procurement, 'a6_budget') ?? budget.value)
const upstreamSpend = computed(() => {
  const used = attr(a6Budget.value, 'used_units'),
    perDollar = attr(a6Budget.value, 'quota_per_usd') ?? attr(budget.value, 'quota_per_usd')
  return finite(used) && finite(perDollar) && perDollar > 0 ? used / perDollar : null
})
const unmatched = computed(() => {
  const values = new Set(
    overviews.value.map((r) => r.d?.stats.unmatched_provider_receipts_full_window).filter(finite),
  )
  return values.size === 1 ? [...values][0] : null
})
const slots = computed(() => totalKnown(overviews.value.map((r) => r.d?.stats.slots)))
const busy = computed(() => totalKnown(overviews.value.map((r) => r.d?.stats.busy)))
const unlimitedSlots = computed(() => overviews.value.some((r) => r.d?.stats.slots_unlimited === true))
const cost = computed(() => totalKnown(served.value.map((m) => m.settled_amount_usd)))
const receipts = computed(() => totalKnown(served.value.map((m) => m.verified_receipts)))
</script>
<template>
  <div class="workspace-stack">
    <template v-if="section === 'ledger'"
      ><div class="signal-strip">
        <SignalTile
          tone="indigo"
          label="已对账 A6 采购费"
          :value="usd(cost.total)"
          :note="cost.count + ' 个模型返回实测金额'"
          :icon="WalletCards"
        /><SignalTile
          tone="teal"
          label="已核回执"
          :value="numberText(receipts.total)"
          unit="笔"
          :note="'所选 ' + registry.hours + ' 小时'"
          :icon="ReceiptText"
        /><SignalTile
          tone="amber"
          :label="continuous ? 'A6 共享钱包余额' : '试点硬额度'"
          :value="usd(continuous ? attr(a6Budget, 'global_balance_usd') : attr(budget, 'hard_total_usd'))"
          :note="continuous ? label(attr(a6Budget, 'wallet_status')) + ' · ' + timeText(attr(a6Budget, 'wallet_verified_at'), 'short') : '所有模型共用的已登记预算'"
          :icon="ShieldCheck"
        /><SignalTile
          tone="blue"
          label="配额单位 / 美元"
          :value="numberText(attr(budget, 'quota_per_usd'))"
          note="按 A6 账本换算"
          :icon="Coins"
        />
      </div>
      <Card v-if="a6Budget" class="surface-card"
        ><template #title
          ><div class="small-section-head">
            <div>
              <h2>{{ continuous ? '按量采购与用量核对' : '共享 A6 预算' }}</h2>
              <p v-if="continuous">商户 Key 按实际请求计量，统一从 A6 钱包扣费。最近轮询 {{ timeText(attr(a6Budget, 'observed_at')) }} · {{ label(attr(a6Budget, 'read_status')) }}</p>
              <p v-else>A6 采购工具的累计读数 · 未关联记录按上游完整账本窗口统计</p>
            </div>
          </div></template
        ><template #content
          ><div class="parameter-grid">
            <div v-if="!continuous">
              <small>总硬额度</small
              ><b>{{ numberText(attr(a6Budget, 'hard_units') ?? attr(budget, 'total_hard_key_quotas_units')) }}</b>
            </div>
            <div>
              <small>{{ continuous ? '已核商户 Key 累计实耗' : '上游累计实耗' }}</small><b>{{ usd(upstreamSpend) }}</b
              ><span>{{ numberText(attr(a6Budget, 'used_units')) }} 配额单位</span>
            </div>
            <div>
              <small>未关联原生请求的上游记录</small><b>{{ numberText(unmatched) }} 笔</b><span>商户归属待核</span>
            </div>
            <div v-if="!continuous">
              <small>可继续分配</small><b>{{ numberText(attr(a6Budget, 'unallocated_units')) }}</b>
            </div>
            <div v-else><small>本轮有效 Key 读数</small><b>{{ numberText(attr(a6Budget, 'observed_keys')) }} / {{ numberText(attr(a6Budget, 'reported_keys')) }}</b></div>
          </div></template
        ></Card
      >
      <Card class="surface-card"
        ><template #title
          ><div class="small-section-head">
            <div>
              <h2>按模型核账</h2>
              <p>公开报价与按请求实际结算的采购金额使用不同计量口径</p>
            </div>
            <a v-if="nativeLink('usage')" :href="nativeLink('usage')" class="tiny-link" target="_blank" rel="noopener noreferrer"
              >原生用量 ↗</a
            >
          </div></template
        ><template #content
          ><div class="table-scroll">
            <table>
              <thead>
                <tr>
                  <th>模型</th>
                  <th>原生状态</th>
                  <th>实测派单</th>
                  <th>已核回执</th>
                  <th>已对账 A6 采购费</th>
                  <th>原生客户计费</th>
                  <th>账本窗口结束</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="m in registry.models" :key="m.model">
                  <td>
                    <a class="tiny-link" :href="modelHref(m.model, 'usage')">{{ poolName(m) }} ↗</a>
                  </td>
                  <td>{{ nativeState(m.native_status) }}</td>
                  <td>{{ numberText(m.dispatched) }}</td>
                  <td>{{ numberText(m.verified_receipts) }}</td>
                  <td>{{ usd(m.settled_amount_usd) }}</td>
                  <td>{{ usd(details.get(m.model)?.overview?.stats.native_customer_amount_usd) }}</td>
                  <td>{{ timeText(details.get(m.model)?.overview?.stats.window_end, 'short') }}</td>
                </tr>
              </tbody>
            </table>
          </div></template
        ></Card
      ></template
    >
    <template v-else-if="section === 'infrastructure'"
      ><div class="signal-strip">
        <SignalTile
          tone="indigo"
          label="已配置原生池"
          :value="numberText(served.length)"
          unit="个"
          note="登记有 Sub2API 原生分组"
          :icon="Boxes"
        /><SignalTile
          tone="blue"
          label="实时在途"
          :value="numberText(busy.total)"
          unit="槽"
          :note="busy.count + ' 个原生池有回读'"
          :icon="Gauge"
        /><SignalTile
          tone="teal"
          label="原生配置槽"
          :value="slotLimit(slots.total, unlimitedSlots)"
          :unit="unlimitedSlots ? '' : '槽'"
          :note="slots.count + ' 个原生池有回读'"
          :icon="Layers3"
        /><SignalTile
          tone="amber"
          label="采集正常模型"
          :value="
            numberText(
              registry.models.filter((m) => ['采集正常', '已核验'].includes(currentMarket(m, registry.as_of)))
                .length,
            )
          "
          :unit="'/ ' + registry.models.length"
          note="各模型独立核验市场数据"
          :icon="Clock3"
        />
      </div>
      <Card class="surface-card"
        ><template #title
          ><div class="small-section-head">
            <div>
              <h2>原生服务与健康状态</h2>
              <p>服务端配置、账号占用与监测来源</p>
            </div>
            <a v-if="nativeLink('groups')" class="tiny-link" :href="nativeLink('groups')" target="_blank" rel="noopener noreferrer"
              >Sub2API 分组 ↗</a
            >
          </div></template
        ><template #content
          ><div class="infra-pools">
            <div v-for="{ m, d } in overviews" :key="m.model">
              <div class="pool-initial" :class="'model-' + identity(m.model, m.vendor ?? m.provider).color">
                <component :is="identity(m.model, m.vendor ?? m.provider).icon" />
              </div>
              <div class="infra-name">
                <b>{{ poolName(m) }}</b
                ><small>原生组 #{{ m.group_id }} · 渠道 #{{ m.channel_id }}</small>
              </div>
              <span class="state-pill" :class="m.native_status === 'serving' ? 'good' : 'caution'">{{
                nativeState(m.native_status)
              }}</span
              ><code>{{ numberText(d?.stats.busy) }} / {{ slotLimit(d?.stats.slots, d?.stats.slots_unlimited) }} 槽</code
              ><a class="tiny-link" :href="modelHref(m.model, 'native')">配置与历史 ↗</a>
            </div>
          </div>
          <p v-if="!served.length" class="empty">尚无已登记的原生池</p></template
        ></Card
      ></template
    >
    <template v-else
      ><Card class="surface-card"
        ><template #content
          ><div class="small-section-head">
            <div>
              <h2>隔离压力证据</h2>
              <p>按原生池检查在途、排队和镜像匹配状态</p>
            </div>
            <Select
              v-if="overviews.length"
              v-model="selected"
              :options="overviews.map((r) => ({ id: r.m.model, name: poolName(r.m) }))"
              option-label="name"
              option-value="id"
              :placeholder="pool ? poolName(pool.m) : '选择模型'"
              aria-label="压力报告模型"
            /></div></template></Card
      ><PressureView v-if="pool?.d" :data="pool.d" />
      <p v-else class="panel empty">当前尚无可核验的原生压力报告</p></template
    >
  </div>
</template>
