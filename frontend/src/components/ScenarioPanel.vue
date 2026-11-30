<script setup lang="ts">
import SellerMark from './SellerMark.vue'
import { ref, computed } from 'vue'
import { ElSelect, ElOption } from 'element-plus/es/components/select/index'
import { attr, entries, finite, fraction, numberText, pct, records, shortSeller, supplierColor, textValue, usd } from '../presentation'
import type { Insights, Overview } from '../schema'
import ChartCanvas from './ChartCanvas.vue'
const props=defineProps<{data:Overview; insights:Insights|null}>()
const cases=computed(()=>records(props.insights?.decision.scenarios))
const selected=ref('base')
const current=computed(()=>cases.value.find(s=>String(s.lost_supplier_id??s.lost_domain)===selected.value))
const nativePlan=computed(()=>props.data.routing)
const archived=computed(()=>nativePlan.value.serving !== true && !Object.keys(nativePlan.value.failovers??{}).length&&Object.keys(nativePlan.value.last_feasible?.failovers??{}).length>0)
const saved=computed(()=>archived.value?nativePlan.value.last_feasible?.failovers:nativePlan.value.failovers)
const ids=computed(()=>[...new Set([...Object.keys(saved.value??{}),...cases.value.map(c=>String(c.lost_supplier_id??c.lost_domain)).filter(id=>/^\d+$/.test(id))])].sort((a,b)=>Number(a)-Number(b)))
const chosen=computed(()=>selected.value==='base'||ids.value.includes(selected.value)?selected.value:'base')
const selectedBase=computed(()=>archived.value?nativePlan.value.last_feasible?.weights:nativePlan.value.weights)
const currentWeights=computed(()=>{
  if(chosen.value==='base')return selectedBase.value
  const native=saved.value?.[chosen.value]
  if(native)return native
  const vals=entries(current.value?.weights)
  return vals.length?Object.fromEntries(vals.filter(([,v])=>finite(v)).map(([k,v])=>[k,(v as number)*100])):null
})
const aligned=computed(()=>!!props.insights?.decision.revision&&props.insights?.decision.revision===(archived.value?nativePlan.value.last_feasible?.revision:nativePlan.value.revision))
const metrics=computed(()=>aligned.value?(chosen.value==='base'?props.insights?.decision.metrics:current.value?.metrics):null)
const outageAggregate=computed(()=>aligned.value?attr(attr(props.insights?.decision,'solver'),'outage_aggregate'):null)
const constraints=computed(()=>aligned.value?records(chosen.value==='base'?props.insights?.decision.constraints:current.value?.constraints):[])
const merchantRows=computed(()=>props.data.merchants.map(m=>({sid:m.supplier_id,base:selectedBase.value?selectedBase.value[String(m.supplier_id)]??0:null,allocation:currentWeights.value?currentWeights.value[String(m.supplier_id)]??0:null})).sort((a,b)=>(b.allocation??-1)-(a.allocation??-1)||a.sid-b.sid))
const chart=computed(()=>({
  grid:{top:12,bottom:38,left:72,right:28},legend:{bottom:0},tooltip:{renderMode:'richText',trigger:'axis',confine:true},
  xAxis:{type:'value',min:0,axisLabel:{formatter:'{value}%'},splitLine:{lineStyle:{color:'#e9eeeb'}}},
  yAxis:{type:'category',inverse:true,data:merchantRows.value.map(m=>shortSeller(m.sid)),axisTick:{show:false}},
  series:[{name:'常态',type:'bar',barMaxWidth:10,data:merchantRows.value.map(m=>m.base),itemStyle:{color:'#bccbc3',borderRadius:[0,3,3,0]}},
    {name:'所选方案',type:'bar',barMaxWidth:10,data:merchantRows.value.map(m=>({value:m.allocation==null?null:Number(m.allocation.toFixed(2)),itemStyle:{color:supplierColor(m.sid),borderRadius:[0,3,3,0]}}))}],
}))
function unit(v:unknown,u:unknown){return u==='fraction'?fraction(v):numberText(v,4)}
</script>
<template><section class="panel"><div class="panel-heading"><div><h2>N−1 停供预案</h2><p>{{ archived?'当前版本无接管配比，展示最近可行的历史版本。':'选择一个故障域，查看该域停供时预存的首派份额。' }}</p></div><el-select v-model="selected" aria-label="故障域停供预案" class="scenario-select"><template #label="{label,value}"><SellerMark v-if="value!=='base'" :id="Number(value)"/>{{label}}</template><el-option label="常态方案" value="base"/><el-option v-for="id in ids" :key="id" :label="shortSeller(id)+' 停供'" :value="id"><SellerMark :id="Number(id)"/>{{shortSeller(id)}} 停供</el-option></el-select></div>
<div class="scenario-grid"><ChartCanvas v-if="currentWeights" class="scenario-chart" :options="chart" description="常态与所选停供方案的各商户份额，完整数值可在下方表格读取。"/><p v-else class="empty">当前没有可核验的分配预案</p>
<div class="scenario-metrics"><div><small>预期单次交付采购成本</small><strong>{{ usd(attr(metrics,'usd_per_expected_delivery')) }}</strong></div><div><small>预测成功率</small><strong>{{ fraction(attr(metrics,'predicted_success')) }}</strong></div><div><small>最弱市场窗口下界</small><strong>{{ fraction(attr(metrics,'worst_market_lower')) }}</strong></div><div><small>最大单商户份额</small><strong>{{ fraction(attr(metrics,'max_supplier_share')) }}</strong></div></div></div>
<p v-if="!aligned" class="muted detail-note">所选配比与本次评分的版本尚未匹配，经济指标待核验。</p>
<p v-if="finite(attr(outageAggregate,'usd_per_expected_delivery'))" class="detail-note muted">已保存 {{ numberText(attr(outageAggregate,'scenario_count')) }} 个故障域。各故障域合计成本 / 合计预期交付为 {{ usd(attr(outageAggregate,'usd_per_expected_delivery')) }}，最差单域为 {{ usd(attr(outageAggregate,'worst_usd_per_expected_delivery')) }}。</p><details class="disclosure"><summary>逐商户变化与约束（{{ merchantRows.length }} 个商户）</summary>
<div class="table-scroll"><table class="plain"><thead><tr><th>商户</th><th>常态份额</th><th>所选份额</th><th>变化 / 百分点</th></tr></thead><tbody><tr v-for="m in merchantRows" :key="m.sid"><td><SellerMark :id="m.sid"/>{{ shortSeller(m.sid) }}</td><td>{{ pct(m.base) }}</td><td>{{ pct(m.allocation) }}</td><td>{{ m.base!=null&&m.allocation!=null?numberText(m.allocation-m.base,2):'—' }}</td></tr></tbody></table></div>
<div v-if="constraints.length" class="table-scroll"><table class="plain"><thead><tr><th>约束</th><th>实值</th><th>门槛</th><th>余量</th><th>判定</th></tr></thead><tbody><tr v-for="(c,i) in constraints" :key="i"><td>{{ c.label||c.key }}</td><td>{{ unit(c.actual,c.unit) }}</td><td>{{ textValue(c.op) }} {{ unit(c.limit,c.unit) }}</td><td>{{ unit(c.slack,c.unit) }}</td><td>{{ c.passed===false?'未通过':c.passed===true?(c.binding?'约束触边':'通过'):'待核验' }}</td></tr></tbody></table></div></details></section></template>
