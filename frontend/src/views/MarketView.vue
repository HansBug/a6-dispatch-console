<script setup lang="ts">
import { workspace } from '../instance.ts'
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { ElPagination } from 'element-plus/es/components/pagination/index'
import type { ModelAllocation } from '../planSchema'
import type { Insights, Listing, Overview } from '../schema'
import type { PublicAnalysis } from '../portfolioSchema'
import { marketState } from '../modelDisplay'
import { allocationSnapshot, SCATTER_OPACITY } from '../marketAllocation'
import SellerMark from '../components/SellerMark.vue'
import { formatSignal, listingKey, normalizeListing, windowLabel } from '../marketSignals'
import { sellerSelected } from '../merchantVisuals'
import { rankedOffers, filterOffers, pagedOffers, offerTag } from '../marketOffers'
import {
  attr,
  fraction,
  label,
  numberText,
  officialUrl,
  seconds,
  sellerTitle,
  shortSeller,
  timeText,
  usd,
} from '../presentation'
import MarketScatter from '../components/MarketScatter.vue'
import MarketComparison from '../components/MarketComparison.vue'
import AccountTable from '../components/AccountTable.vue'

const props = defineProps<{
  plan?: ModelAllocation
  model?: string
  data: Overview | null
  insights: Insights | null
  market?: PublicAnalysis | null
}>()
const emit = defineEmits<{ merchant: [id: number, listing?: Listing] }>()
const selectedModel = computed(() => props.model ?? props.insights?.model ?? props.data?.model ?? '')
const native = computed(() => (props.data?.model === selectedModel.value ? props.data : null))
const insights = computed(() => (props.insights?.model === selectedModel.value ? props.insights : null))
const currentPublic = computed(() => (props.market?.model === selectedModel.value ? props.market : null))
const now = ref(Date.now())
const allocation = computed(() =>
  allocationSnapshot(selectedModel.value, native.value, currentPublic.value, insights.value, now.value, props.plan),
)
let expire: ReturnType<typeof setTimeout> | undefined
watch(
  [selectedModel, native, currentPublic],
  () => {
    now.value = Date.now()
  },
  { flush: 'sync' },
)
watch(
  () => allocation.value.expiryMs,
  (deadline) => {
    clearTimeout(expire)
    if (deadline !== null)
      expire = setTimeout(
        () => {
          now.value = Date.now()
        },
        Math.max(1, deadline - Date.now() + 5),
      )
  },
  { immediate: true },
)
onBeforeUnmount(() => clearTimeout(expire))
const source = computed(() => {
  const publicAnalysis = currentPublic.value
  const published = publicAnalysis?.market
  if (published)
    return {
      rows: published.listings,
      asof: published.asof,
      scope: published.scope,
      status: publicAnalysis?.market_status,
      windows: published.windows,
    }
  const booked = insights.value?.market
  if (booked)
    return {
      rows: booked.listings,
      asof: booked.as_of,
      scope: booked.scope,
      status: booked.status,
      windows: booked.windows,
    }
  return null
})
const listings = computed(() => {
  if (!source.value) return []
  const bindings = new Map(
    [...(insights.value?.market.listings ?? []), ...(insights.value?.decision.accounts ?? [])]
      .filter((r) => r.account_id != null)
      .map((r) => [listingKey(r), r] as const),
  )
  const customers = new Map((native.value?.merchants ?? []).map((m) => [m.account_id, m] as const))
  const byOffer = new Map(
    (native.value?.merchants ?? []).flatMap((m) =>
      m.listing_id == null ? [] : [[listingKey({ ...m, listing_id: m.listing_id }), m] as const],
    ),
  )
  return source.value.rows.flatMap((candidate) => {
    const ids = candidate as Partial<Listing>
    const ref =
      typeof ids.supplier_id === 'number' &&
      typeof ids.channel_id === 'number' &&
      typeof ids.listing_id === 'number'
        ? bindings.get(listingKey(ids as Listing))
        : undefined
    const pool =
      typeof ids.listing_id === 'number' &&
      typeof ids.channel_id === 'number' &&
      typeof ids.supplier_id === 'number'
        ? byOffer.get(listingKey(ids as Listing))
        : undefined
    const row = normalizeListing(
      pool ? { ...candidate, account_id: pool.account_id } : candidate,
      selectedModel.value,
      source.value?.windows,
      ref,
      pool ?? customers.get(ids.account_id ?? ref?.account_id ?? -1),
    )
    return row ? [row] : []
  })
})
const segment = ref('market'),
  scope = ref('all'),
  sort = ref('latency'),
  search = ref(''),
  page = ref(1)
const tabs = computed(() =>
  native.value
    ? [
        ['market', 'A6 公开行情'],
        ['compare', '跨平台对照'],
        ['native', '原生账号'],
      ]
    : [['market', 'A6 公开行情']],
)
const ranked = computed(() => rankedOffers(listings.value, allocation.value, sellerSelected, sort.value))
const sorted = computed(() => filterOffers(ranked.value, scope.value, search.value))
const visibleRows = computed(() => sorted.value.map((offer) => offer.row))
const perPage = 12
const visible = computed(() =>
  pagedOffers(sorted.value, page.value, perPage).map((offer) => ({
    ...offer.row,
    purchaseTag: offerTag(offer, allocation.value),
    tier: offer.tier,
  })),
)
const supplierCount = computed(() => new Set(listings.value.map((r) => r.supplier_id)).size)
const marketUrl = computed(
  () => workspace.api_origin ? workspace.api_origin + '/?model=' + encodeURIComponent(selectedModel.value) + '#/market' : undefined,
)
const rawUrl = computed(() => {
  const url = officialUrl(attr(currentPublic.value?.source, 'market_url'))
  return url && new URL(url).pathname === '/api/marketplace/public/channels/search' ? url : null
})
watch([scope, sort, search], () => (page.value = 1))
watch(
  () => sorted.value.length,
  (n) => {
    page.value = Math.min(page.value, Math.max(1, Math.ceil(n / perPage)))
  },
)
watch(selectedModel, () => {
  segment.value = 'market'
  scope.value = 'all'
  search.value = ''
  page.value = 1
})
watch(native, (v) => {
  if (!v) segment.value = 'market'
})
</script>

<template>
  <div class="view-stack model-market-view">
    <div class="panel market-toolbar">
      <div class="market-tabs" aria-label="市场数据视图">
        <button
          v-for="[value, title] in tabs"
          :key="value"
          type="button"
          :aria-pressed="segment === value"
          @click="segment = value"
        >
          {{ title }}
        </button>
      </div>
      <div class="market-links">
        <a v-if="marketUrl" class="out-link" :href="marketUrl" target="_blank" rel="noopener noreferrer">A6 模型广场 ↗</a>
        <a v-if="rawUrl" class="out-link" :href="rawUrl" target="_blank" rel="noopener noreferrer"
          >官方挂牌数据 ↗</a
        >
      </div>
    </div>
    <template v-if="segment === 'market'">
      <template v-if="source">
        <section class="panel filter-panel">
          <div class="market-heading">
            <div>
              <h2>模型市场行情</h2>
              <p>
                {{ numberText(listings.length) }} 条挂牌 · {{ numberText(supplierCount) }} 家商户 ·
                {{ label(source.scope) }}
              </p>
            </div>
            <div class="market-asof">
              <span>{{
                marketState(
                  source.status,
                  currentPublic?.expires_at,
                  undefined,
                  currentPublic?.data_freshness,
                  currentPublic?.latest_collection,
                )
              }}</span
              ><time>{{ timeText(source.asof) }}</time>
            </div>
          </div>
          <div class="market-filters">
            <label
              >搜索<input
                v-model="search"
                type="search"
                aria-label="搜索商户或挂牌"
                placeholder="商户、渠道或挂牌 ID"
            /></label>
            <label
              >挂牌范围<select v-model="scope" aria-label="挂牌范围">
                <option value="all">全部挂牌</option>
                <option value="available">当前可用</option>
                <option value="eligible">通过策略筛选</option>
                <option v-if="native" value="bound">已绑定账号</option>
              </select></label
            >
            <span>当前匹配 {{ numberText(visibleRows.length) }} 条</span>
          </div>
        </section>
        <MarketScatter
          :model="selectedModel"
          :rows="visibleRows"
          :listings="listings"
          :allocation="allocation"
          @merchant="(id, r) => emit('merchant', id, r)"
        />
        <section class="panel offers">
          <div class="market-heading">
            <div>
              <h2>商户与挂牌</h2>
              <p>按采购份额从高到低列出主用挂牌，其后依次为备用、全局入选商户的其他挂牌与其余挂牌。</p>
            </div>
            <label class="sort-select"
              >组内排序<select v-model="sort" aria-label="挂牌排序">
                <option value="latency">首字较快</option>
                <option value="price">输入价较低</option>
                <option value="availability">可用率较高</option>
                <option value="cache">缓存指标较高</option>
                <option value="cost">估算采购费较低</option>
                <option value="throughput">吞吐较高</option>
              </select></label
            >
          </div>
          <div class="table-scroll">
            <table aria-label="商户挂牌明细">
              <thead>
                <tr>
                  <th>商户 / 渠道</th>
                  <th>输入 / 输出报价</th>
                  <th>首字 P50</th>
                  <th>最近 4h 成功 / 尝试</th>
                  <th>24h 市场缓存指标</th>
                  <th>估算采购费 / 标准请求</th>
                  <th>认证 / 原生账号</th>
                  <th>A6 报价</th>
                </tr>
              </thead>
              <tbody>
                <tr
                  v-for="m in visible"
                  :key="listingKey(m)"
                  :data-listing="m.listing_id"
                  :data-purchase-tier="m.tier"
                >
                  <td>
                    <button class="seller-btn" type="button" @click="emit('merchant', m.supplier_id, m)">
                      <SellerMark :id="m.supplier_id" :style="{ opacity: SCATTER_OPACITY }" />
                      {{ sellerTitle(m) }}</button
                    ><span v-if="m.purchaseTag" class="purchase-badge">{{ m.purchaseTag }}</span
                    ><small class="cell-sub"
                      ><template v-if="sellerTitle(m) !== shortSeller(m.supplier_id)"
                        >{{ shortSeller(m.supplier_id) }} · </template
                      >渠道 {{ m.channel_id }} · 挂牌 {{ m.listing_id }}</small
                    >
                  </td>
                  <td>{{ usd(m.prices?.input) }} / {{ usd(m.prices?.output) }}</td>
                  <td>{{ m.p50_ttft_ms == null ? '无有效首字样本' : seconds(m.p50_ttft_ms) }}</td>
                  <td>{{ windowLabel(m) }}</td>
                  <td>{{ m.cache_index == null ? label(m.cache_state) : fraction(m.cache_index) }}</td>
                  <td>{{ formatSignal(m.modeled_usd, 'modeled') }}</td>
                  <td>
                    {{ label(m.badge)
                    }}<small class="cell-sub">{{
                      m.account_id == null ? '未绑定' : '账号 #' + m.account_id
                    }}</small>
                  </td>
                  <td>
                    <a
                      v-if="officialUrl(m.listing_url)"
                      class="out-link"
                      :href="officialUrl(m.listing_url)!"
                      target="_blank"
                      rel="noopener noreferrer"
                      >商户报价 ↗</a
                    >
                  </td>
                </tr>
              </tbody>
            </table>
          </div>
          <p v-if="!visible.length" class="empty">当前筛选没有匹配的挂牌。</p>
          <div v-if="sorted.length > perPage" class="pager">
            <el-pagination
              v-model:current-page="page"
              :page-size="perPage"
              :total="sorted.length"
              :pager-count="5"
              layout="prev, pager, next"
            />
          </div>
        </section>
      </template>
      <p v-else class="panel empty">这个模型的公开市场快照尚未读取。</p>
    </template>
    <MarketComparison
      v-else-if="segment === 'compare' && native"
      :data="native"
      :insights="insights"
      @merchant="(id) => emit('merchant', id)"
    />
    <AccountTable
      v-else-if="native"
      :data="native"
      :insights="insights"
      @merchant="(id) => emit('merchant', id)"
    />
  </div>
</template>

<style scoped>
.market-toolbar,
.market-heading,
.market-filters {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
}
.market-toolbar {
  padding: 8px 14px;
}
.market-links {
  display: flex;
  flex-wrap: wrap;
  gap: 12px;
}
.market-tabs {
  display: flex;
  align-items: center;
  gap: 4px;
  flex-wrap: wrap;
}
.market-tabs button {
  border: 0;
  background: transparent;
  cursor: pointer;
  color: var(--muted, #58667d);
  font: inherit;
  font-size: 13px;
  border-radius: 5px;
  padding: 7px 12px;
}
.market-tabs button[aria-pressed='true'] {
  background: #edecfb;
  color: #373583;
  font-weight: 650;
}
.market-heading {
  padding: 17px 20px 12px;
}
.market-heading h2 {
  margin: 0;
  font-size: 19px;
}
.market-heading p,
.market-asof,
.market-filters,
.sort-select {
  margin: 3px 0 0;
  color: var(--muted, #58667d);
  font-size: 12px;
}
.market-asof {
  display: grid;
  gap: 3px;
  text-align: right;
}
.market-asof time {
  font-variant-numeric: tabular-nums;
}
.market-filters {
  padding: 0 20px 15px;
  justify-content: flex-start;
}
.market-filters label,
.sort-select {
  display: flex;
  align-items: center;
  gap: 6px;
}
.market-filters input,
.market-filters select,
.sort-select select {
  border: 1px solid var(--line, #c8d2e1);
  border-radius: 6px;
  padding: 7px 9px;
  font: inherit;
  background: #fff;
  color: var(--ink, #23314b);
}
.purchase-badge {
  display: inline-block;
  margin: 2px 0 2px 5px;
  padding: 2px 5px;
  border-radius: 4px;
  background: #eef1fa;
  color: #414d78;
  font-size: 11px;
  white-space: nowrap;
  font-variant-numeric: tabular-nums;
}
.offers .seller-btn {
  font-weight: 650;
  color: var(--accent, #4248a9);
}
.offers .pager {
  padding: 12px 17px;
}
@media (max-width: 700px) {
  .market-heading,
  .market-filters {
    padding-inline: 14px;
  }
  .market-heading h2 {
    font-size: 17px;
  }
  .market-toolbar {
    padding-inline: 8px;
  }
  .market-tabs button {
    padding-inline: 7px;
  }
  .market-filters {
    gap: 8px;
  }
  .market-filters input {
    max-width: 175px;
  }
  .market-asof {
    text-align: left;
  }
}
</style>
