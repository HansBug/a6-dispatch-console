<script setup lang="ts">
import type { PlanComparison } from '../planComparison'
import { fraction, label, shortSeller, timeText } from '../presentation'
import SellerMark from './SellerMark.vue'

defineProps<{ comparison: PlanComparison }>()

function preparationReason(reason: string | null | undefined) {
  if (!reason || reason === 'enrollment_pending') return '等待准备回执'
  const translated = label(reason)
  return translated === reason ? '等待准备回执' : translated
}
</script>

<template>
  <section class="plan-comparison" aria-label="当前派单与全市场目标">
    <h3>当前派单与全市场目标</h3>
    <p v-if="comparison.confirmed">方案 #{{ comparison.id }} 已由网关核验，现有商户继续派单。</p>
    <p v-else>
      <template v-if="comparison.appliedPlanId"
        >最近核验的派单方案为 #{{ comparison.appliedPlanId }}。</template
      >
      <template v-else-if="comparison.gatewayOpen === true">网关最近回读为已开放。</template>
      <template v-else-if="comparison.gatewayOpen === false">网关最近回读为已关闭。</template>
      <template v-else-if="comparison.gateEnabled == null">网关当前派单状态待核验。</template>
      <template v-if="comparison.gatewayOpen == null && comparison.gateEnabled != null">
        网关开关已{{ comparison.gateEnabled ? '开启，派单能力待核验' : '关闭' }}。
      </template>
      <template v-if="comparison.feasible">本轮方案 #{{ comparison.id }} 等待网关核验。</template>
      <template v-else>本轮方案 #{{ comparison.id }} 没有可派容量。</template>
    </p>
    <table aria-label="挂牌当前与目标份额">
      <colgroup>
        <col class="listing" />
        <col class="share" />
        <col class="share" />
        <col />
      </colgroup>
      <thead>
        <tr>
          <th scope="col">商户 / 挂牌</th>
          <th scope="col">{{ comparison.confirmed ? '当前派单份额' : '本轮可派份额' }}</th>
          <th scope="col">全市场目标份额</th>
          <th scope="col">挂牌状态</th>
        </tr>
      </thead>
      <tbody>
        <tr v-for="row in comparison.rows" :key="row.key">
          <th scope="row">
            <SellerMark :id="row.identity.supplier_id" /><b>{{ shortSeller(row.identity.supplier_id) }}</b>
            <span v-if="row.name"> · {{ row.name }}</span>
            <small class="cell-sub"
              >渠道 {{ row.identity.channel_id }} · 挂牌 {{ row.identity.listing_id }}</small
            >
          </th>
          <td>
            <strong>{{ fraction(row.currentShare) }}</strong>
          </td>
          <td>
            {{ fraction(row.targetShare) }}
            <small v-if="row.targetRole === 'standby'" class="cell-sub">目标备用</small>
          </td>
          <td>
            <template v-if="row.recheck || row.candidate">
              <small v-if="row.recoverCapacity" class="cell-sub">恢复容量候选</small>
              <template v-if="row.receipt?.state === 'ready'">{{
                row.recheck ? '原绑定已复核，待下轮计算' : '已核验，待下轮计算'
              }}</template>
              <template v-else
                >{{ row.recheck ? '原绑定待复核' : '待准备'
                }}<small class="cell-sub">{{ preparationReason(row.receipt?.reason) }}</small></template
              >
              <time v-if="row.receipt" class="cell-sub" :datetime="row.receipt.checked_at">{{
                timeText(row.receipt.checked_at)
              }}</time>
            </template>
            <template v-else-if="row.blocked">
              {{ label(row.blocked.reason) }}
              <small v-if="row.blocked.bound_channel_id && row.blocked.bound_listing_id" class="cell-sub">
                已绑定渠道 {{ row.blocked.bound_channel_id }} · 挂牌 {{ row.blocked.bound_listing_id }}
              </small>
            </template>
            <template v-else-if="row.currentRole === 'standby'">{{
              comparison.confirmed ? '已核验备用' : '本轮备用'
            }}</template>
            <template v-else-if="row.currentRole">{{
              comparison.confirmed ? '派单中' : '本轮可派'
            }}</template>
            <template v-else>仅在全市场目标中</template>
          </td>
        </tr>
      </tbody>
    </table>
  </section>
</template>

<style scoped>
.plan-comparison {
  min-width: 0;
  margin: 1rem 0 1.3rem;
}
.plan-comparison h3 {
  margin: 0;
  font-size: 1rem;
}
.plan-comparison p {
  color: var(--muted);
  font-size: 0.86rem;
  margin: 0.25rem 0 0.7rem;
}
.plan-comparison table {
  table-layout: fixed;
  white-space: normal;
}
.listing {
  width: 34%;
}
.share {
  width: 18%;
}
.plan-comparison td,
.plan-comparison th {
  overflow-wrap: anywhere;
  vertical-align: top;
  padding: 0.55rem 0.6rem;
}
.plan-comparison tbody th {
  color: var(--ink);
  background: transparent;
  font-weight: 400;
  border-top: 0;
}
@media (max-width: 650px) {
  .plan-comparison td,
  .plan-comparison th {
    padding: 0.45rem 0.2rem;
  }
}
</style>
