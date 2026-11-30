<script setup lang="ts">
import SellerMark from '../components/SellerMark.vue'
import { computed } from 'vue'
import { ElTag } from 'element-plus/es/components/tag/index'
import { Connection, Finished, Odometer, User } from '@element-plus/icons-vue'
import { label, numberText, slotLimit, pressureMode, seconds, shortSeller, timeText, yes } from '../presentation'
import type { Overview, Trial } from '../schema'
import StatCard from '../components/StatCard.vue'
import ChartCanvas from '../components/ChartCanvas.vue'
const props=defineProps<{data:Overview}>()
const p=computed(()=>props.data.pressure), kind=computed(()=>pressureMode(p.value?.kind)), s=computed(()=>props.data.stats)
const samples=computed(()=>Object.entries(p.value?.peak_per_account??{}).map(([id,peak])=>({name:'#'+id, peak,account:props.data.merchants.find(m=>m.account_id===Number(id))})))
const trialRows=computed(()=>[
  {label:'多客户并发',v:p.value},{label:'备用账号场景',v:p.value?.standby_workload},{label:'单客户并发',v:p.value?.single_user},{label:'单客户超额',v:p.value?.single_user_overflow}
].filter(x=>x.v!=null) as {label:string;v:Trial}[])
const chart=computed(()=>({
  grid:{left:35,right:13,top:28,bottom:48},legend:{bottom:0},tooltip:{trigger:'axis',renderMode:'richText',confine:true},
  xAxis:{type:'category',data:samples.value.map(m=>m.name)},yAxis:{type:'value',name:'并发槽',minInterval:1,splitLine:{lineStyle:{color:'#e5ede8'}}},
  series:[{name:'测试峰值',type:'bar',data:samples.value.map(m=>m.peak),barMaxWidth:33,itemStyle:{color:'#1b856c',borderRadius:[3,3,0,0]}},
    {name:'本次测试上限',type:'line',symbol:'circle',data:samples.value.map(()=>p.value?.account_cap),itemStyle:{color:'#ba8650'},lineStyle:{type:'dashed'}}],
}))
</script>
<template><div class="view-stack"><div class="metrics"><StatCard label="当前原生在途" :value="numberText(s.busy)" unit="槽" :detail="'实时回读 '+timeText(data.routing.native_verified_at,'clock')" :icon="Connection"/><StatCard label="在线配置总槽位" :value="slotLimit(s.slots,s.slots_unlimited)" unit="槽" :detail="data.merchants.length+' 个原生账号'" :icon="Odometer"/><StatCard label="夹具客户并发" :value="numberText(p?.downstream_user_concurrency)" unit="槽" detail="压力报告中记录的试点客户配置" :icon="User"/><StatCard label="隔离实测峰值" :value="kind==='unknown'?'—':numberText(p?.peak_inflight)" unit="槽" :detail="kind==='historical'?'历史 v2 夹具':kind==='direct'?(p?.archival?'历史原生直连隔离夹具':'原生直连隔离夹具'):'等待压力证据'" :icon="Finished"/></div>
<section class="panel"><div class="panel-heading"><div><h2>{{ kind==='direct'?(p?.archival?'历史原生直连压力报告':'原生直连压力验证'):kind==='historical'?'历史 v2 压力验证':'压力证据' }}</h2><p>{{ kind==='historical'?'旧版签名入口与模拟上游的归档结果。':kind==='direct'?'隔离 Sub2API 实例直接接收原型号请求，固定渠道连接模拟上游。':'尚无可识别的隔离试验归档。' }}</p></div>
<el-tag disable-transitions :type="kind==='direct'&&p?.evidence_status==='matched_native_image'?'success':'info'" round>{{ kind==='historical'?'历史夹具':kind==='unknown'?'待核验':label(p?.evidence_status) }}</el-tag></div>
<div v-if="p && kind!=='unknown'" class="pressure-grid"><div><ChartCanvas v-if="samples.length" :options="chart" class="plot" description="每个原生账号的隔离实测并发峰值，逐项数字见下表。"/><div class="mini-cells"><div v-for="m in samples" :key="m.name"><small>{{ m.name }} · <SellerMark v-if="m.account" :id="m.account.supplier_id"/>{{ shortSeller(m.account?.supplier_id) }}</small><strong>{{ numberText(m.peak) }} <em>/ {{ numberText(p.account_cap) }}</em></strong></div></div></div>
<dl class="facts padded"><div><dt>试验时间</dt><dd>{{ timeText(p.asof) }}</dd></div><div><dt>并发客户端</dt><dd>{{ numberText(p.clients) }}</dd></div><div><dt>排队 / 采样</dt><dd>{{ numberText(p.queued_at_sample) }} 笔</dd></div><div><dt>外部供应商调用</dt><dd>{{ numberText(p.external_provider_calls) }} 笔</dd></div><div><dt>试验镜像</dt><dd>{{ p.tested_image||'—' }}</dd></div><div><dt>镜像回读时间</dt><dd>{{ timeText(p.runtime_verified_at) }}</dd></div><div><dt>运行镜像</dt><dd>{{ p.runtime_image||'—' }}</dd></div><div><dt>账号清单匹配</dt><dd>{{ yes(p.roster_matches_current) }}</dd></div></dl></div>
<div v-if="trialRows.length&&kind!=='unknown'" class="table-scroll"><table><thead><tr><th>隔离场景</th><th>成功 / 请求</th><th>HTTP 状态</th><th>错误</th><th>在途峰值</th><th>采样排队</th><th>总用时</th></tr></thead><tbody><tr v-for="r in trialRows" :key="r.label"><td>{{ r.label }}</td><td>{{ numberText(r.v.successes) }} / {{ numberText(r.v.requests) }}</td><td>{{ Object.entries(r.v.status_counts??{}).map(([key,val])=>key+' × '+numberText(val)).join(' · ')||'—' }}</td><td>{{ numberText(r.v.errors) }}</td><td>{{ numberText(r.v.peak_inflight) }}</td><td>{{ numberText(r.v.queued_at_sample) }}</td><td>{{ seconds(r.v.elapsed_ms) }}</td></tr></tbody></table></div>
<details v-if="p?.tested_image_id||p?.history?.length" class="disclosure"><summary>镜像与历史压力证据</summary><dl class="facts"><div><dt>试验镜像摘要</dt><dd>{{ p.tested_image_id||'—' }}</dd></div><div><dt>运行镜像摘要</dt><dd>{{ p.runtime_image_id||'—' }}</dd></div></dl><p v-for="record in p.history" :key="String(record.asof)">历史隔离夹具 · {{ timeText(record.asof) }} · {{ numberText(record.requests) }} 笔 · 峰值 {{ numberText(record.peak_inflight) }} 槽</p></details>
</section><section class="panel"><div class="panel-heading"><div><h2>原生账号当前占用</h2><p>Sub2API 实时并发回读 · {{ timeText(data.routing.native_verified_at) }}</p></div></div><div class="live-slots"><div v-for="m in data.merchants" :key="m.account_id"><div><strong>#{{ m.account_id }}</strong><span><SellerMark :id="m.supplier_id"/>{{ shortSeller(m.supplier_id) }}</span></div><div class="slot-bar" :aria-label="'在途 '+numberText(m.busy)+'，上限 '+slotLimit(m.concurrency)"><i v-for="n in Math.min(m.concurrency??0,16)" :key="n" :class="{used:m.busy!=null&&n<=m.busy}"></i></div><code>{{ numberText(m.busy) }} / {{ slotLimit(m.concurrency) }}</code></div></div></section>
</div></template>
