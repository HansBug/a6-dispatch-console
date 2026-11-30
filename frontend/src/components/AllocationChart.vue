<script setup lang="ts">
import SellerMark from './SellerMark.vue'
import { computed, ref } from 'vue'
import { ElOption, ElSelect } from 'element-plus/es/components/select/index'
import ChartCanvas from './ChartCanvas.vue'
import { allocationScenarios, pct, shortSeller, supplierColor, weightAt } from '../presentation'
import type { Overview } from '../schema'
const props=defineProps<{ data:Overview }>()
const emit=defineEmits<{ merchant:[id:number] }>()
function outageSupplier(value:unknown){const hit=typeof value==='string'?/^(?:case|last)-([0-9]+)$/.exec(value):null;return hit?Number(hit[1]):null}
const selection=ref('live')
const options=computed(()=>allocationScenarios(props.data.routing))
const selected=computed(()=>options.value.find(s=>s.id===selection.value) ?? options.value[0])
const rows=computed(()=>props.data.merchants.map(m=>({id:m.supplier_id,w:weightAt(selected.value.weights,m.supplier_id)})).sort((a,b)=>(b.w??-1)-(a.w??-1)||a.id-b.id))
const active=computed(()=>rows.value.filter(r=>r.w!==null&&r.w>0))
const chart=computed(()=>({
  tooltip:{renderMode:'richText',confine:true,formatter:'{b}  {c}%'},
  series:[{ type:'pie', radius:['71%','94%'], center:['50%','50%'], label:{show:false}, labelLine:{show:false},
    stillShowZeroSum:false, emphasis:{scaleSize:3}, emptyCircleStyle:{color:'#e9efec'}, itemStyle:{borderWidth:3,borderColor:'#fff',borderRadius:3},
    data:active.value.map(r=>({name:shortSeller(r.id),value:Number((r.w as number).toFixed(2)),itemStyle:{color:supplierColor(r.id)}})) }],
}))
</script>
<template>
<section class="panel allocation">
  <div class="panel-heading"><div><h2>首派份额分布</h2><p>新会话在原生账号间的分配比例</p></div>
    <el-select v-model="selection" aria-label="查看份额方案" class="scenario-select" size="small"><template #label="{value,label}"><SellerMark v-if="outageSupplier(value)" :id="outageSupplier(value)"/>{{ label }}</template><el-option v-for="s in options" :key="s.id" :label="s.label" :value="s.id"><SellerMark v-if="outageSupplier(s.id)" :id="outageSupplier(s.id)"/>{{ s.label }}</el-option></el-select>
  </div>
  <div class="allocation-body">
    <div class="ring"><ChartCanvas :options="chart" description="所选方案的首派百分比，旁列逐项列出" @select="i=>active[i] && emit('merchant',active[i].id)" /><div class="ring-label"><strong>{{ selected.weights ? active.length : '—' }}</strong><span>{{ selected.weights ? '获配商户' : '份额待核' }}</span></div></div>
    <div class="ring-list"><button v-for="r in rows" :key="r.id" type="button" @click="emit('merchant',r.id)"><SellerMark :id="r.id"/><span>{{ shortSeller(r.id) }}</span><b>{{ pct(r.w) }}</b></button><span v-if="!rows.length" class="muted">尚无已核验账号</span></div>
  </div>
  <div class="panel-foot">{{ selected.note }}<code v-if="selected.revision">{{ selected.revision }}</code></div>
</section>
</template>
