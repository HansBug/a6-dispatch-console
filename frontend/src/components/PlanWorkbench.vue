<script setup lang="ts">
import { computed } from 'vue'
import Card from 'primevue/card'
import Button from 'primevue/button'
import { exposureLabel } from '../exposure'
import { canEdit, errorText } from '../control'
import { currentPlan, merchantEstimates, type ModelAllocation } from '../planSchema'
import { listingKey } from '../marketSignals'
import { planComparison } from '../planComparison'
import { useExposureChange } from '../workspaceQueries'
import {
  attr,
  finite,
  fraction,
  label,
  numberText,
  officialUrl,
  seconds,
  shortSeller,
  timeText,
  usd,
} from '../presentation'
import { sellerColor } from '../merchantVisuals'
import SellerMark from './SellerMark.vue'
import PlanComparison from './PlanComparison.vue'

const props = defineProps<{ allocation: ModelAllocation }>()
const current = computed(() => currentPlan(props.allocation))
const shown = computed(() => current.value ?? props.allocation.last_success)
const evidence = computed(() =>
  props.allocation.latest?.evidence?.market ? props.allocation.latest.evidence : shown.value?.evidence,
)
const telemetry = computed(() => evidence.value?.analysis?.telemetry)
const strategy = computed(() => shown.value?.plan)
const relaxedCap = computed(() => {
  const normal = strategy.value?.normal_merchant_cap,
    limit = strategy.value?.merchant_cap
  return finite(normal) && finite(limit) && limit > normal + 1e-8
})
const estimates = computed(() => (shown.value ? merchantEstimates(shown.value) : []))
const comparison = computed(() => planComparison(props.allocation))
const exposure = computed(() => props.allocation.exposure)
const change = useExposureChange()
const stateNames = {
  queued: '等待计算',
  running: '计算中',
  ready: '计算完成',
  infeasible: '当前无可行方案',
  error: '计算失败',
  paused: '计算已暂停',
}
const publication = computed(() => exposureLabel(exposure.value))
const meterOnly = computed(() => attr(telemetry.value, 'meter_only_requests'))
const requests = computed(() => {
  const outcomes = attr(telemetry.value, 'sample_requests')
  return finite(outcomes) ? outcomes + (finite(meterOnly.value) ? meterOnly.value : 0) : null
})
function setDesired(desired: boolean) {
  if (canEdit.value && !change.isPending.value)
    change.mutate({ model: props.allocation.model, desired, version: exposure.value.version })
}
</script>
<template>
  <div class="workspace-stack plan-workbench">
    <Card class="surface-card">
      <template #title>
        <div class="small-section-head">
          <div>
            <h2>预计采购分配</h2>
            <p>按商户查看下一轮采购份额和计算依据</p>
          </div>
          <span class="state-pill" :class="allocation.status === 'ready' ? 'good' : 'caution'" role="status">
            {{ stateNames[allocation.status] }}
          </span>
        </div>
      </template>
      <template #content>
        <p v-if="allocation.latest?.reason" class="notice" role="status">
          {{ label(allocation.latest.reason) }}
        </p>
        <div class="plan-times">
          <span
            >计算时间 <b>{{ timeText(allocation.latest?.calculated_at) }}</b></span
          >
          <span
            >市场采样 <b>{{ timeText(evidence?.market?.asof ?? evidence?.observed_at) }}</b></span
          >
          <span v-if="evidence?.expires_at"
            >快照有效至 <b>{{ timeText(evidence.expires_at) }}</b></span
          >
          <span v-if="allocation.next_run_at"
            >下次计算 <b>{{ timeText(allocation.next_run_at) }}</b></span
          >
          <a
            v-if="officialUrl(attr(evidence?.source, 'market_url'))"
            class="tiny-link"
            :href="officialUrl(attr(evidence?.source, 'market_url'))!"
            target="_blank"
            rel="noopener noreferrer"
            >查看挂牌来源 ↗</a
          >
        </div>
        <div v-if="telemetry" class="sample-summary" aria-label="近期实测证据">
          <div>
            <small>近期实测请求</small><strong>{{ numberText(requests) }} 笔</strong
            ><small v-if="meterOnly">仅计量 {{ numberText(meterOnly) }} 笔</small>
          </div>
          <div>
            <small>失败请求</small><strong>{{ numberText(attr(telemetry, 'failed_requests')) }} 笔</strong>
          </div>
          <div>
            <small>已核验回执</small
            ><strong>{{ numberText(attr(telemetry, 'verified_receipts')) }} 笔</strong>
          </div>
          <div>
            <small>最后实测时间</small><strong>{{ timeText(attr(telemetry, 'last_sample_at')) }}</strong>
          </div>
        </div>
        <p v-if="requests === 0" class="muted">
          当前样本窗口有 0 笔真实请求。首次分配采用市场数据，收到真实用量后调整权重。
        </p>
        <p v-if="!current && shown" class="notice">
          <strong>上次可行方案</strong> · {{ timeText(shown.calculated_at) }}
        </p>
        <aside v-if="strategy?.continuity_state === 'degraded'" class="plan-risk" aria-label="采购方案冗余">
          <strong>采购冗余降级</strong>
          <dl>
            <div>
              <dt>{{ relaxedCap ? '单商户集中度已放宽' : '单商户集中度' }}</dt>
              <dd>
                常态上限 {{ fraction(strategy.normal_merchant_cap) }} · 本轮上限
                {{ fraction(strategy.merchant_cap) }}
              </dd>
            </div>
            <div>
              <dt>每小时负载</dt>
              <dd>
                可承接 {{ numberText(strategy.usable_forecast_per_hour, 2) }} 次 · 预测需求
                {{ numberText(strategy.requested_forecast_per_hour, 2) }} 次
              </dd>
            </div>
            <div>
              <dt>N−1 主用商户停供</dt>
              <dd v-if="strategy.outage_coverage">
                可接管 {{ numberText(strategy.outage_coverage.covered_suppliers) }} /
                {{ numberText(strategy.outage_coverage.primary_suppliers) }} 个场景， 常态上限下可承接预测全负载
                {{ numberText(strategy.outage_coverage.full_demand_normal_cap) }} /
                {{ numberText(strategy.outage_coverage.primary_suppliers) }}。 最差可承接
                {{ numberText(strategy.outage_coverage.worst_usable_forecast_per_hour, 2) }} 次/小时。
              </dd>
              <dd v-else>尚无停供场景统计</dd>
            </div>
          </dl>
          <p v-if="strategy.continuity_reasons?.length">
            {{ strategy.continuity_reasons.map((reason) => label(reason)).join(' · ') }}
          </p>
        </aside>
        <PlanComparison v-if="comparison" :comparison="comparison" />
        <div v-if="estimates.length" class="table-scroll">
          <table aria-label="预计采购分配">
            <thead>
              <tr>
                <th>商户 / 挂牌</th>
                <th>预计采购比例</th>
                <th>预计采购费 / 次</th>
                <th>预计缓存读占比</th>
                <th>预计交付率 / 首字</th>
                <th>真实请求 / 回执</th>
                <th>实测权重</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="row in estimates" :key="listingKey(row)">
                <td>
                  <SellerMark :id="row.supplier_id" /><b>{{ shortSeller(row.supplier_id) }}</b>
                  <span v-if="row.supplier_name"> · {{ row.supplier_name }}</span>
                  <small class="cell-sub">渠道 {{ row.channel_id }} · 挂牌 {{ row.listing_id }}</small>
                </td>
                <td>
                  <strong>{{ fraction(row.share) }}</strong>
                  <small class="share-track"
                    ><i
                      :style="{ width: fraction(row.share), backgroundColor: sellerColor(row.supplier_id) }"
                  /></small>
                </td>
                <td>{{ usd(row.cost_per_attempt) }}</td>
                <td>{{ fraction(row.input_token_read_fraction) }}</td>
                <td>
                  {{ fraction(row.p_success)
                  }}<small class="cell-sub">{{ seconds(row.planning_ttft_ms) }}</small>
                </td>
                <td>
                  {{ numberText(row.local_outcomes) }} / {{ numberText(row.verified_receipts) }}
                  <small class="cell-sub">{{ timeText(row.last_sample_at, 'short') }}</small>
                </td>
                <td>
                  成功 {{ fraction(row.reliability_local_weight) }} · 首字
                  {{ fraction(row.latency_local_weight) }}
                  <small class="cell-sub"
                    >价格 {{ fraction(row.price_local_weight) }} · 缓存
                    {{ fraction(row.cache_local_weight) }}</small
                  >
                </td>
              </tr>
            </tbody>
          </table>
          <p class="form-note">每项实测权重的剩余部分来自市场数据。采购费以每次请求的美元金额计。</p>
        </div>
        <p v-else class="empty" role="status">
          {{
            allocation.status === 'queued' || allocation.status === 'running'
              ? '正在获取此型号的公开挂牌与近期实测。计算完成后，商户和预计采购比例会自动显示。'
              : '本次没有可分配的商户。'
          }}
        </p>
        <details v-if="allocation.history.length > 1" class="disclosure">
          <summary>最近计算记录</summary>
          <div class="model-facts">
            <div v-for="item in allocation.history" :key="item.id">
              <time>{{ timeText(item.calculated_at) }}</time>
              <span
                >{{ stateNames[item.status as keyof typeof stateNames] ?? label(item.status) }} · #{{
                  item.id
                }}</span
              >
            </div>
          </div>
        </details>
      </template>
    </Card>
    <Card class="surface-card exposure-card">
      <template #title>
        <div class="small-section-head">
          <div>
            <h2>向 Sub2API 开放</h2>
            <p>此开关仅影响 {{ allocation.model }}。</p>
          </div>
          <button
            type="button"
            class="exposure-switch"
            role="switch"
            aria-label="向 Sub2API 开放"
            :disabled="
              !canEdit || change.isPending.value || (!exposure.desired && allocation.status === 'paused')
            "
            :aria-checked="exposure.desired"
            @click="setDesired(!exposure.desired)"
          >
            <i aria-hidden="true" />
          </button>
        </div>
      </template>
      <template #content>
        <div class="exposure-facts" aria-live="polite">
          <span
            class="state-pill"
            :class="publication === '已生效' ? 'good' : exposure.status === 'error' ? 'caution' : 'neutral'"
            >{{ publication }}</span
          >
          <span
            >期望设置 <b>{{ exposure.desired ? '开放' : '关闭' }}</b></span
          >
          <span
            >最近回读
            <b>{{
              exposure.effective == null || !exposure.checked_at
                ? '待核验'
                : exposure.effective
                  ? '已开放'
                  : '已关闭'
            }}</b></span
          >
          <time v-if="exposure.checked_at">{{ timeText(exposure.checked_at) }}</time>
        </div>
        <p v-if="exposure.group_id || exposure.channel_id || exposure.applied_plan_id" class="form-note">
          <span v-if="exposure.group_id">分组 #{{ exposure.group_id }}　</span>
          <span v-if="exposure.channel_id">渠道 #{{ exposure.channel_id }}　</span>
          <span v-if="exposure.applied_plan_id">已发布方案 #{{ exposure.applied_plan_id }}</span>
        </p>
        <p v-if="change.isPending.value" role="status">正在保存此型号的开放设置…</p>
        <p v-if="exposure.reason" class="notice">{{ label(exposure.reason) }}</p>
        <p v-if="change.error.value" class="notice notice-danger" role="alert">
          {{ errorText(change.error.value) }}
        </p>
        <Button
          v-if="canEdit && exposure.status === 'error'"
          size="small"
          outlined
          :disabled="change.isPending.value"
          @click="setDesired(exposure.desired)"
          >重试发布</Button
        >
      </template>
    </Card>
  </div>
</template>
<style scoped>
.plan-risk {
  padding: 0.8rem 1rem;
  margin: 0.7rem 0 1rem;
  border: 1px solid #dfce9f;
  background: #fffaf0;
  border-radius: 9px;
  color: #59421c;
}
.plan-risk dl {
  display: flex;
  flex-wrap: wrap;
  gap: 0.6rem 2rem;
  margin: 0.5rem 0;
}
.plan-risk dt {
  font-weight: 600;
  font-size: 0.82rem;
}
.plan-risk dd,
.plan-risk p {
  margin: 0.15rem 0 0;
  font-size: 0.85rem;
  line-height: 1.5;
}

.plan-workbench {
  margin: 0 0 1.1rem;
}
.plan-times,
.exposure-facts {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 0.4rem 1.5rem;
  color: var(--muted);
  font-size: 0.84rem;
}
.plan-times b,
.exposure-facts b {
  color: var(--ink);
  font-variant-numeric: tabular-nums;
}
.plan-times {
  margin-bottom: 0.8rem;
}
.sample-summary {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(145px, 1fr));
  gap: 1rem;
  border-block: 1px solid var(--line);
  padding: 0.8rem 0;
  margin: 0.5rem 0 1rem;
}
.sample-summary small,
.sample-summary strong {
  display: block;
}
.sample-summary small {
  color: var(--muted);
}
.sample-summary strong {
  margin-top: 0.15rem;
  font-size: 0.95rem;
}
.share-track {
  display: block;
  width: 4.4rem;
  height: 0.28rem;
  border-radius: 1rem;
  background: #e7e6ef;
  margin-top: 0.35rem;
}
.share-track i {
  display: block;
  height: 100%;
  border-radius: inherit;
  background: #6b58bb;
}
.exposure-switch {
  width: 2.8rem;
  height: 1.6rem;
  border: 0;
  border-radius: 1rem;
  background: #778192;
  padding: 0.19rem;
  cursor: pointer;
}
.exposure-switch i {
  display: block;
  width: 1.22rem;
  height: 1.22rem;
  background: white;
  border-radius: 50%;
}
.exposure-switch[aria-checked='true'] {
  background: #6352b6;
}
.exposure-switch[aria-checked='true'] i {
  margin-left: auto;
}
.exposure-switch:focus-visible {
  outline: 3px solid #5547a8;
  outline-offset: 3px;
}
.exposure-switch:disabled {
  cursor: default;
  opacity: 0.7;
}
</style>
