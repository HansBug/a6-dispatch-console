<script setup lang="ts">
import SellerMark from './SellerMark.vue'
import { sellerColor } from '../merchantVisuals'
import { computed } from 'vue'
import type { Insights, Overview } from '../schema'
import { fraction, numberText, seconds, shortSeller, timeText, usd } from '../presentation'
import ChartCanvas from './ChartCanvas.vue'
const props=defineProps<{ data:Overview; insights:Insights|null }>()
const emit=defineEmits<{ merchant:[id:number] }>()
const rows=computed(()=>props.data.merchants.map(m=>{
  const offer=props.insights?.market.listings.find(q=>q.supplier_id===m.supplier_id&&q.channel_id===m.channel_id)
  return {m,offer,rate:m.completed!=null&&m.attempts?m.completed/m.attempts:null}
}))
const latency=computed(()=>({
 grid:{left:45,right:16,top:27,bottom:50},legend:{bottom:0},tooltip:{trigger:'axis',renderMode:'richText',confine:true},
 xAxis:{type:'category',data:rows.value.map(r=>shortSeller(r.m.supplier_id)),axisLabel:{color:(name:string)=>sellerColor(Number(name.slice(1)))}},
 yAxis:{type:'value',name:'P50 · 秒',splitLine:{lineStyle:{color:'#e4ece6'}}},
 series:[{name:'A6 公开首字',type:'bar',barMaxWidth:24,data:rows.value.map(r=>r.offer?.p50_ttft_ms==null?null:Number((r.offer.p50_ttft_ms/1000).toFixed(3))),itemStyle:{color:'#398c75',borderRadius:[3,3,0,0]}},
 {name:'本地实测首字',type:'bar',barMaxWidth:24,data:rows.value.map(r=>r.m.p50_ttft_ms==null?null:Number((r.m.p50_ttft_ms/1000).toFixed(3))),itemStyle:{color:'#5287ae',borderRadius:[3,3,0,0]}}]
}))
</script>
<template><section class="panel"><div class="panel-heading"><div><h2>A6 与本地实测对照</h2><p>按商户与固定渠道匹配同一报价。市场记录与本地业务分别使用其来源窗口。</p></div></div>
<ChartCanvas v-if="rows.some(r=>r.offer?.p50_ttft_ms!=null||r.m.p50_ttft_ms!=null)" class="plot" :options="latency" description="每个已绑定渠道的 A6 公开首字与本地实测首字 P50（秒），请参阅逐项数据。" @select="i=>rows[i]&&emit('merchant',rows[i].m.supplier_id)"/>
<div class="panel-foot"><span>市场快照 {{ timeText(insights?.market.as_of) }}</span><span>业务窗口 {{ timeText(data.stats.window_start,'short') }} – {{ timeText(data.stats.window_end,'short') }}</span></div>
<div class="table-scroll"><table><thead><tr><th>商户 / 原生账号</th><th>首字 P50 · A6 / 本地</th><th>成功率 · A6 24h / 本地</th><th>吞吐 t/s · A6 / 本地</th><th>缓存 · A6 指标 / 本地读占比</th><th>本地已结算采购费</th></tr></thead><tbody>
<tr v-for="r in rows" :key="r.m.account_id"><td><button class="seller-btn" @click="emit('merchant',r.m.supplier_id)"><SellerMark :id="r.m.supplier_id"/>{{ shortSeller(r.m.supplier_id) }}</button> / #{{ r.m.account_id }}</td><td>{{ seconds(r.offer?.p50_ttft_ms) }} / {{ seconds(r.m.p50_ttft_ms) }}</td><td>{{ fraction(r.offer?.success_rate_24h) }} / {{ fraction(r.rate) }}<small class="cell-sub">本地完成 {{ numberText(r.m.completed) }} / {{ numberText(r.m.attempts) }} 笔</small></td><td>{{ numberText(r.offer?.throughput_tps,2) }} / {{ numberText(r.m.generated_tps,2) }}</td><td>{{ fraction(r.offer?.cache_index) }} / {{ fraction(r.m.cache_read_fraction) }}</td><td>{{ usd(r.m.spend_usd) }}</td></tr></tbody></table></div>
</section></template>
