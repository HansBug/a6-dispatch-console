<script setup lang="ts">
import SellerMark from '../components/SellerMark.vue'
import { sellerColor } from '../merchantVisuals'
import { computed, ref } from 'vue'
import { ElOption, ElSelect } from 'element-plus/es/components/select/index'
import { ElTag } from 'element-plus/es/components/tag/index'
import { Coin, DataAnalysis, Tickets, Wallet } from '@element-plus/icons-vue'
import { fraction, label, nativeLink, numberText, seconds, shortSeller, stateTone, timeText, usd, yes } from '../presentation'
import type { Overview } from '../schema'
import ChartCanvas from '../components/ChartCanvas.vue'
import StatCard from '../components/StatCard.vue'
const props=defineProps<{data:Overview}>()
const emit=defineEmits<{merchant:[id:number]}>()
const merchant=ref(0), source=ref('all')
const s=computed(()=>props.data.stats)
const rows=computed(()=>props.data.requests.filter(r=>(!merchant.value||r.supplier_id===merchant.value)&&(source.value==='all'||r.source===source.value)))
const buckets=computed(()=>{
  const start=Date.parse(s.value.window_start??''), end=Date.parse(s.value.window_end??'')
  if(!(end>start))return []
  const n=6,width=(end-start)/n
  const bins=Array.from({length:n},(_,i)=>({time:timeText(start+i*width,'short'),success:0,failed:0,samples:[] as number[]}))
  for(const r of rows.value){
    const stamp=Date.parse(r.completed_at??'')
    if(!Number.isFinite(stamp)||stamp<start||stamp>end)continue
    const bin=bins[Math.min(n-1,Math.floor((stamp-start)/width))]
    if(r.outcome==='success')bin.success++; else if(r.outcome&&r.outcome!=='unknown')bin.failed++
    if(r.ttft_ms!=null)bin.samples.push(r.ttft_ms/1000)
  }
  return bins.map(bin=>({...bin,p50:bin.samples.length?Number(bin.samples.sort((a,b)=>a-b)[Math.ceil(bin.samples.length*.5)-1].toFixed(3)):null}))
})
const timeline=computed(()=>({
  grid:{left:38,right:44,top:32,bottom:58},legend:{bottom:0,data:['成功','其他已知结果','首字 P50']},tooltip:{trigger:'axis',renderMode:'richText',confine:true},
  xAxis:{type:'category',data:buckets.value.map(b=>b.time),axisLabel:{hideOverlap:true}},
  yAxis:[{type:'value',name:'笔',minInterval:1,splitLine:{lineStyle:{color:'#e8edea'}}},{type:'value',name:'秒',splitLine:{show:false}}],
  series:[{name:'成功',type:'bar',stack:'calls',barMaxWidth:36,data:buckets.value.map(b=>b.success),itemStyle:{color:'#338d76'}},{name:'其他已知结果',type:'bar',stack:'calls',barMaxWidth:36,data:buckets.value.map(b=>b.failed),itemStyle:{color:'#c38a58'}},{name:'首字 P50',type:'line',yAxisIndex:1,symbolSize:7,itemStyle:{color:'#4778a8'},data:buckets.value.map(b=>b.p50)}],
}))
const receiptMerchants=computed(()=>props.data.merchants.filter(m=>!merchant.value||m.supplier_id===merchant.value))
const receipts=computed(()=>({
  grid:{left:38,right:14,top:24,bottom:54},legend:{bottom:0},tooltip:{trigger:'axis',renderMode:'richText',confine:true},
  xAxis:{type:'category',data:receiptMerchants.value.map(m=>shortSeller(m.supplier_id)),axisLabel:{hideOverlap:true,color:(name:string)=>sellerColor(Number(name.slice(1)))}},
  yAxis:{type:'value',name:'回执 / 笔',minInterval:1,splitLine:{lineStyle:{color:'#e8edea'}}},
  series:[{name:'已结算',type:'bar',stack:'bills',barMaxWidth:32,data:receiptMerchants.value.map(m=>m.settled_receipts),itemStyle:{color:'#238469'}},
    {name:'待核对',type:'bar',stack:'bills',barMaxWidth:32,data:receiptMerchants.value.map(m=>m.receipts==null||m.settled_receipts==null?null:m.receipts-m.settled_receipts),itemStyle:{color:'#d5a661',borderRadius:[3,3,0,0]}}],
}))
</script>
<template><div class="view-stack">
<div v-if="data.availability.telemetry?.status === 'stale'" class="notice" role="status"><strong>账本更新已延迟</strong><span>下方保留截至 {{ timeText(s.window_end) }} 的历史窗口数据。</span></div>
<div class="metrics"><StatCard label="已对账 A6 采购费" :value="usd(s.spend_usd)" :detail="'已结算回执 '+numberText(s.settled_receipts)+' / '+numberText(s.receipts)" :icon="Wallet"/><StatCard label="原生客户计费" :value="usd(s.native_customer_amount_usd)" detail="Sub2API 账本 · 完整会计窗口" :icon="Coin"/><StatCard label="原生直连派单" :value="numberText(s.native_attempts)" unit="笔" :detail="'选定窗口内历史入口 '+numberText(s.legacy_attempts)+' 笔'" :icon="DataAnalysis"/><StatCard label="已核账派单" :value="numberText(s.verified)" unit="笔" :detail="'账本数据截至 '+timeText(s.a6_data_through,'short')" :icon="Tickets"/></div>
<div class="cover-note"><span>业务窗口</span><strong>{{ timeText(s.window_start) }} – {{ timeText(s.window_end) }}</strong><span>{{ yes(s.window_complete,'覆盖完整','部分覆盖') }} · 结算水位{{ yes(s.window_fully_settled,'已覆盖窗口','仍在推进') }}</span><a v-if="nativeLink('usage')" class="out-link" :href="nativeLink('usage')" target="_blank" rel="noopener noreferrer">原生用量列表 ↗</a></div>
<section class="panel"><div class="panel-heading"><div><h2>原生计量与采购核对</h2><p>按服务端归属的 token 样本和已核对回执统计</p></div></div><div class="meter-grid">
<div><small>输入 / 输出 token</small><b>{{ numberText(s.input_tokens) }} / {{ numberText(s.output_tokens) }}</b><span>{{ numberText(s.metered_requests) }} 笔完整计量</span></div>
<div><small>缓存读取 token</small><b>{{ numberText(s.cached_input_tokens) }}</b><span>本地读取占比 {{ fraction(s.cache_read_fraction) }}</span></div>
<div v-if="s.outcome_samples != null || s.meter_only_requests != null"><small>已知结果 / 仅计量</small><b>{{ numberText(s.outcome_samples) }} / {{ numberText(s.meter_only_requests) }} 笔</b><span>仅计量的请求尚无业务结果</span></div>
<div><small>流式生成吞吐</small><b>{{ numberText(s.generated_tps,2) }} t/s</b><span>{{ numberText(s.tps_samples) }} 个可用样本</span></div>
<div><small>原生新首派 / 续接</small><b>{{ numberText(s.native_new_attempts) }} 笔</b><span>窗口内记录的续接 {{ numberText(s.affinity_attempts) }} 笔</span></div>
<div><small>A6 结算配额</small><b>{{ numberText(s.quota_units) }}</b><span>{{ numberText(data.budget?.quota_per_usd) }} 单位 / 美元</span></div>
</div></section>
<div class="view-controls"><div class="filter-row"><el-select v-model="merchant" aria-label="按商户筛选用量" class="compact-select"><template #label="{label,value}"><SellerMark v-if="Number(value)>0" :id="Number(value)"/>{{ label }}</template><el-option label="全部商户" :value="0"/><el-option v-for="m in data.merchants" :key="m.supplier_id" :label="shortSeller(m.supplier_id)" :value="m.supplier_id"><SellerMark :id="m.supplier_id"/>{{ shortSeller(m.supplier_id) }}</el-option></el-select><el-select v-model="source" aria-label="按派单来源筛选" class="compact-select"><el-option label="全部来源" value="all"/><el-option label="原生直连" value="sub2_native"/><el-option label="历史入口" value="legacy_edge"/></el-select></div></div>
<div class="two-panels"><section class="panel"><div class="panel-heading"><div><h2>完成量与首字时间</h2><p>按完成时间分桶，显示筛选后的最近 {{ rows.length }} 条明细。接口最多返回 64 条。</p></div></div><ChartCanvas v-if="rows.length && buckets.length" class="plot" :options="timeline" description="筛选后最近明细的完成量与首字P50趋势，原始记录在下表。"/><p v-else class="empty">当前筛选没有可绘制的派单明细</p></section>
<section class="panel"><div class="panel-heading"><div><h2>A6 账单回执</h2><p>按商户统计整个业务窗口的结算进度</p></div></div><ChartCanvas v-if="receiptMerchants.some(m=>m.receipts!=null)" class="plot" :options="receipts" description="每个商户已结算与待核账的回执数量" @select="i=>receiptMerchants[i]&&emit('merchant',receiptMerchants[i].supplier_id)"/><p v-else class="empty">本窗口回执待核验</p><details class="disclosure"><summary>查看逐商户回执数</summary><p v-for="m in receiptMerchants" :key="m.supplier_id"><SellerMark :id="m.supplier_id"/>{{ shortSeller(m.supplier_id) }} · 已结算 {{ numberText(m.settled_receipts) }} / {{ numberText(m.receipts) }} 笔 · {{ usd(m.spend_usd) }}</p></details></section></div>
<section class="panel"><div class="panel-heading"><div><h2>派单与核账明细</h2><p>新会话与续接按原生记录归类 · 北京时间</p></div><span class="ink-tag">{{ numberText(rows.length) }} 条</span></div><div class="table-scroll"><table><thead><tr><th>收到时间</th><th>商户 / 账号</th><th>来源 / 派单类型</th><th>结果</th><th>首字时间</th><th>实收渠道</th><th>核账 / 配额单位</th><th>A6 采购费</th></tr></thead><tbody><tr v-for="(r,i) in rows" :key="i"><td>{{ timeText(r.ts,'short') }}</td><td><button class="seller-btn" @click="emit('merchant',r.supplier_id)"><SellerMark :id="r.supplier_id"/>{{ shortSeller(r.supplier_id) }}</button> / #{{ r.account_id }}</td><td>{{ label(r.source) }} · {{ label(r.kind) }}</td><td><el-tag disable-transitions size="small" :type="stateTone(r.outcome)">{{ label(r.outcome) }}</el-tag></td><td>{{ seconds(r.ttft_ms) }}</td><td>{{ numberText(r.actual_channel_id) }}</td><td>{{ label(r.billing_status) }} / {{ numberText(r.quota_units) }}</td><td>{{ usd(r.cost_usd) }}</td></tr></tbody></table></div><p v-if="!rows.length" class="empty">当前窗口和筛选下没有可列出的明细</p></section>
</div></template>
