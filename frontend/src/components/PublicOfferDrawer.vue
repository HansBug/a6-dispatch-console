<script setup lang="ts">
import SellerMark from './SellerMark.vue'
import Drawer from 'primevue/drawer'
import { fraction, label, numberText, officialUrl, seconds, sellerTitle, shortSeller, timeText, usd } from '../presentation'
import type { Listing } from '../schema'
defineProps<{offer:Listing;model:string;asOf?:string|null}>()
const emit=defineEmits<{close:[]}>()
</script>
<template><Drawer :visible="true" position="right" class="public-drawer" :header="sellerTitle(offer)+' · 挂牌详情'" @update:visible="v=>{if(!v)emit('close')}"><code>{{ model }}</code><h3><SellerMark :id="offer.supplier_id"/>{{ shortSeller(offer.supplier_id) }} · 渠道 {{ offer.channel_id }}</h3><small>挂牌 #{{ offer.listing_id }} · {{ timeText(asOf) }}</small><dl class="facts"><div><dt>认证</dt><dd>{{ label(offer.badge) }}</dd></div><div><dt>输入 / 输出报价</dt><dd>{{ usd(offer.prices?.input) }} / {{ usd(offer.prices?.output) }}</dd></div><div><dt>缓存读取 / 写入报价</dt><dd>{{ usd(offer.prices?.cache_read) }} / {{ usd(offer.prices?.cache_write) }}</dd></div><div><dt>首字 P50 / 吞吐</dt><dd>{{ seconds(offer.p50_ttft_ms) }} / {{ numberText(offer.throughput_tps,2) }} t/s</dd></div><div><dt>24 小时成功率</dt><dd>{{ fraction(offer.success_rate_24h) }}</dd></div><div><dt>市场缓存指标</dt><dd>{{ fraction(offer.cache_index) }}</dd></div></dl><div class="link-actions"><a class="action-link" v-if="officialUrl(offer.merchant_url)" :href="officialUrl(offer.merchant_url)!" target="_blank" rel="noopener noreferrer">A6 商户报价 ↗</a><a v-if="officialUrl(offer.listing_url)" class="action-link" :href="officialUrl(offer.listing_url)!" target="_blank" rel="noopener noreferrer">挂牌数据 ↗</a></div></Drawer></template>
