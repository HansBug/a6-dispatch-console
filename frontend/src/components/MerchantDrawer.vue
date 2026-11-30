<script setup lang="ts">
import SellerMark from './SellerMark.vue'
import { computed } from 'vue'
import { ElButton } from 'element-plus/es/components/button/index'
import { ElDrawer } from 'element-plus/es/components/drawer/index'
import { ElTag } from 'element-plus/es/components/tag/index'
import type { Insights, Listing, Overview } from '../schema'
import { fraction, keyLimit, slotLimit, label, nativeAccountLink, sellerTitle, numberText, officialUrl, pct, seconds, shortSeller, timeText, usd, yes } from '../presentation'
import ChartCanvas from './ChartCanvas.vue'
import { sellerColor } from '../merchantVisuals'
const props=defineProps<{id:number|null; quoted?:Listing|null; data:Overview; insights:Insights|null}>()
const emit=defineEmits<{ close:[]; calculate:[id:number] }>()
const bound=computed(()=>props.data.merchants.find(m=>m.supplier_id===props.id && (!props.quoted||(m.account_id===props.quoted.account_id&&m.channel_id===props.quoted.channel_id&&(m.listing_id==null||m.listing_id===props.quoted.listing_id)))))
const account=computed(()=>props.insights?.decision.accounts.find(m=>m.supplier_id===props.id && (!props.quoted||m.listing_id===props.quoted.listing_id)))
const offer=computed(()=>props.quoted ?? props.insights?.market.listings.find(m=>m.supplier_id===props.id && m.channel_id===bound.value?.channel_id) ?? account.value)
const serialized=computed(()=>!!props.quoted || !!props.insights?.market.listings.find(m=>m.listing_id===offer.value?.listing_id))
const ranges=computed(()=>(serialized.value?props.insights?.market.windows:props.insights?.decision.windows)??[])
const windows=computed(()=>offer.value?.windows??[])
const chart=computed(()=>({
  color:[sellerColor(props.id),'#758293'],
  grid:{left:40,right:16,top:24,bottom:35},tooltip:{renderMode:'richText',trigger:'axis',confine:true},
  legend:{data:['成功率','Wilson 下界'],bottom:0,textStyle:{color:'#516961',fontSize:11}},
  xAxis:{type:'category',data:windows.value.map((_,i)=>'窗 '+(i+1))},yAxis:{type:'value',min:0,max:100,axisLabel:{formatter:'{value}%'},splitLine:{lineStyle:{color:'#e6ece8'}}},
  series:[{name:'成功率',type:'line',symbolSize:8,data:windows.value.map(w=>w.rate==null?null:Number((w.rate*100).toFixed(2)))},
    {name:'Wilson 下界',type:'line',symbolSize:8,data:windows.value.map(w=>w.wilson==null?null:Number((w.wilson*100).toFixed(2)))}],
}))
function calculate(){ if(props.id!=null)emit('calculate',props.id) }
</script>
<template>
<el-drawer :model-value="id!==null" class="merchant-drawer" :title="(offer?sellerTitle(offer):shortSeller(id))+' · 商户详情'" size="min(580px, 100vw)" @update:model-value="val=>{if(!val)emit('close')}">
  <div class="drawer-content"><div class="drawer-intro"><div class="seller-code"><SellerMark :id="id"/>{{ shortSeller(id) }}<span v-if="offer?.badge" class="seller-badge">{{ label(offer.badge) }}</span></div><p v-if="offer">{{ offer.channel_name || 'A6 渠道' }} · 渠道 {{ offer.channel_id }} · 挂牌 {{ offer.listing_id }}</p><p v-else>当前 A6 报价待核验</p></div>
  <div class="link-actions"><a v-if="officialUrl(offer?.merchant_url)" :href="officialUrl(offer?.merchant_url)!" target="_blank" rel="noopener noreferrer" class="action-link">A6 商户报价 ↗</a><a v-if="officialUrl(offer?.listing_url)" :href="officialUrl(offer?.listing_url)!" target="_blank" rel="noopener noreferrer" class="action-link">挂牌原始数据 ↗</a><a v-if="bound && nativeAccountLink(account?.native_account_url,data.routing.group_id)" :href="nativeAccountLink(account?.native_account_url,data.routing.group_id)" target="_blank" rel="noopener noreferrer" class="action-link">{{ account?.native_account_url?.includes('search=')?'在 Sub2 查看此账号':'Sub2API 账号列表' }} ↗</a></div>
  <div v-if="offer" class="drawer-section"><h3>A6 挂牌报价</h3><small class="muted">USD / 百万 token · {{ timeText(serialized?insights?.market.as_of:insights?.decision.as_of) }}</small>
  <dl class="facts"><div><dt>输入 / 输出</dt><dd>{{ usd(offer.prices?.input) }} / {{ usd(offer.prices?.output) }}</dd></div><div><dt>缓存读取 / 写入</dt><dd>{{ usd(offer.prices?.cache_read) }} / {{ usd(offer.prices?.cache_write) }}</dd></div><div><dt>挂牌状态 / 保证金</dt><dd>{{ yes(offer.available,'可用','不可用') }} / {{ usd(offer.bond_usd,2) }}</dd></div><div><dt>市场首字 P50 / 吞吐</dt><dd>{{ seconds(offer.p50_ttft_ms) }} / {{ numberText(offer.throughput_tps,1) }} t/s</dd></div><div><dt>24 小时 / 7 天成功率</dt><dd>{{ fraction(offer.success_rate_24h) }} / {{ fraction(offer.success_rate_7d) }}</dd></div><div><dt>最近成功</dt><dd>{{ timeText(offer.last_success_at) }}</dd></div><div><dt>市场缓存指标</dt><dd>{{ label(offer.cache_state) }}<template v-if="offer.cache_state==='rate'||offer.cache_state==='zero'"> · {{ fraction(offer.cache_index) }}</template></dd></div></dl></div>
  <div v-if="windows.length" class="drawer-section"><h3>三个连续市场窗口</h3><ChartCanvas class="small-chart" :options="chart" description="三段市场窗口的成功率和 Wilson 下界，具体分母和百分比列于下表。"/>
    <div class="table-scroll"><table class="plain"><thead><tr><th>北京时间</th><th>成功 / 样本</th><th>成功率</th><th>Wilson 下界</th></tr></thead><tbody><tr v-for="(w,i) in windows" :key="i"><td>{{ timeText(ranges[i]?.start,'short') }} – {{ timeText(ranges[i]?.end,'short') }}</td><td>{{ numberText(w.k) }} / {{ numberText(w.n) }}</td><td>{{ fraction(w.rate) }}</td><td>{{ fraction(w.wilson) }}</td></tr></tbody></table></div></div>
  <div class="drawer-section"><h3>Sub2API 原生账号</h3><template v-if="bound"><dl class="facts"><div v-if="account?.native_account_name"><dt>原生账号名称</dt><dd>{{ account.native_account_name }}</dd></div><div><dt>账号 / 原生组</dt><dd>#{{ bound.account_id }} / #{{ data.routing.group_id }}</dd></div><div><dt>在途 / 配置上限</dt><dd>{{ numberText(bound.busy) }} / {{ slotLimit(bound.concurrency) }}</dd></div><div><dt>生效 / 常态份额</dt><dd>{{ pct(bound.effective_share) }} / {{ pct(bound.share) }}</dd></div><div><dt>实测新首派 / 窗口占比</dt><dd>{{ numberText(bound.native_new_attempts) }} 笔 / {{ pct(bound.observed_new_share) }}</dd></div><div><dt>实测完成 / 已知结果</dt><dd>{{ numberText(bound.completed) }} / {{ numberText(bound.outcome_samples) }} · 共 {{ numberText(bound.attempts) }} 笔派单</dd></div><div><dt>实测首字 P50 / P95</dt><dd>{{ seconds(bound.p50_ttft_ms) }} / {{ seconds(bound.p95_ttft_ms) }}</dd></div><div><dt>输入 / 输出 token</dt><dd>{{ numberText(bound.input_tokens) }} / {{ numberText(bound.output_tokens) }}</dd></div><div><dt>本地缓存读取 / 输入</dt><dd>{{ numberText(bound.cached_input_tokens) }} · {{ fraction(bound.cache_read_fraction) }}</dd></div><div><dt>本地生成吞吐 / 样本</dt><dd>{{ numberText(bound.generated_tps,2) }} t/s · {{ numberText(bound.tps_samples) }}</dd></div><div><dt>A6 Key 计量 / 累计用量</dt><dd>{{ keyLimit(bound.a6_quota) }} / {{ numberText(bound.a6_quota?.used_units) }} 单位</dd></div><div v-if="data.procurement?.profile === 'continuous'"><dt>固定渠道 / 自动接受调价</dt><dd>{{ yes(bound.a6_quota?.route_effective,'生效','未生效') }} / {{ yes(bound.a6_quota?.auto_accept,'开启','关闭') }}</dd></div><div v-if="data.procurement?.profile === 'continuous'"><dt>采购观测</dt><dd>{{ label(bound.a6_quota?.read_status) }} · {{ timeText(bound.a6_quota?.verified_at,'short') }}</dd></div><div v-if="bound.native_quota"><dt>原生已用 / 限额</dt><dd>{{ usd(bound.native_quota?.used_usd) }} / {{ usd(bound.native_quota?.limit_usd) }}</dd></div><div><dt>每次已核成功请求的采购费</dt><dd>{{ usd(account?.observed?.usd_per_verified_completed_request) }}</dd></div><div><dt>已核成功数 / 采购费</dt><dd>{{ numberText(account?.observed?.verified_completed_count) }} 笔 / {{ usd(account?.observed?.verified_completed_spend_usd) }}</dd></div><div><dt>计量样本数 / 输入 / 输出 token</dt><dd>{{ numberText(account?.observed?.verified_completed_metered_count) }} / {{ numberText(account?.observed?.verified_completed_input_tokens) }} / {{ numberText(account?.observed?.verified_completed_output_tokens) }}</dd></div><div><dt>已结算 / 回执</dt><dd>{{ numberText(bound.settled_receipts) }} / {{ numberText(bound.receipts) }} · {{ usd(bound.spend_usd) }}</dd></div></dl></template><p v-else class="empty-inline">该挂牌尚无可核验的原生绑定。</p></div>
  <div v-if="(account?.exclusions?.length||offer?.exclusions?.length)" class="drawer-section"><h3>采购筛选</h3><div class="tag-wrap"><el-tag disable-transitions v-for="reason in (account?.exclusions ?? offer?.exclusions)" :key="reason" type="warning">{{ label(reason) }}</el-tag></div></div>
  <el-button v-if="account" type="primary" @click="calculate">查看该商户采购演算 →</el-button>
  </div>
</el-drawer>
</template>
