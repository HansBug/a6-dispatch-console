<script setup lang="ts">
import { computed } from 'vue'
import Card from 'primevue/card'
import Tag from 'primevue/tag'
import { ArrowRight, ArrowUpRight, Clock3, Coins, Gauge, Database } from '@lucide/vue'
import type { PoolSummary } from '../portfolioSchema'
import { identity, nativeState, poolName } from '../modelDisplay'
import { exposureLabel } from '../exposure'
import { modelHref } from '../navigation'
import { fraction, numberText, seconds, usd } from '../presentation'
const props = defineProps<{ item: PoolSummary }>()
const theme = computed(() => identity(props.item.model, props.item.vendor ?? props.item.provider)),
  s = computed(() => props.item.market_signals)
</script>
<template>
  <Card class="pool-card" :class="'model-' + theme.color"
    ><template #content>
      <div class="pool-cover">
        <span class="cover-grid" aria-hidden="true"></span>
        <div class="pool-mark"><component :is="theme.icon" :size="33" :stroke-width="1.45" /></div>
        <Tag
          :class="(item.exposure ? item.exposure.status === 'on' : item.native_status === 'serving') ? 'status-positive' : 'status-neutral'"
          :value="item.exposure ? exposureLabel(item.exposure) : item.enabled === false ? '采样暂停' : nativeState(item.native_status)"
        />
      </div>
      <div class="pool-core">
        <h3>
          <a :href="modelHref(item.model)">{{ poolName(item) }}</a>
        </h3>
        <code>{{ item.model }}</code>
        <div class="pool-prices">
          <div>
            <small>公开输入起价</small><b>{{ usd(s?.lowest_input_usd_per_million, 5) }}</b>
          </div>
          <div>
            <small>公开输出起价</small><b>{{ usd(s?.lowest_output_usd_per_million, 5) }}</b>
          </div>
          <span>USD / 百万 token</span>
        </div>
        <dl class="pool-signals">
          <div>
            <dt><Clock3 />挂牌首字 P50 中位数</dt>
            <dd>{{ seconds(s?.median_p50_ttft_ms) }}</dd>
          </div>
          <div>
            <dt><Gauge />24h 成功率中位数</dt>
            <dd>{{ fraction(s?.median_success_rate_24h) }}</dd>
          </div>
          <div>
            <dt><Database />缓存指标中位数</dt>
            <dd>{{ fraction(s?.median_cache_index) }}</dd>
          </div>
          <div>
            <dt><Coins />实测已对账采购费</dt>
            <dd>{{ usd(item.settled_amount_usd) }}</dd>
          </div>
        </dl>
        <div class="pool-foot">
          <span>{{ numberText(item.exact_listings) }} 条挂牌</span
          ><a :href="modelHref(item.model)">进入模型 <ArrowRight :size="15" /></a>
        </div>
      </div> </template
  ></Card>
</template>
