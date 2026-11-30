<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { init, use, type ECharts, type EChartsCoreOption } from 'echarts/core'
import { BarChart, LineChart, PieChart, ScatterChart } from 'echarts/charts'
import { GridComponent, LegendComponent, TooltipComponent, MarkLineComponent } from 'echarts/components'
import { CanvasRenderer } from 'echarts/renderers'

use([BarChart, LineChart, PieChart, ScatterChart, GridComponent, LegendComponent, TooltipComponent, MarkLineComponent, CanvasRenderer])
const props=defineProps<{ options: EChartsCoreOption; description: string }>()
const emit=defineEmits<{ select:[index:number] }>()
const node=ref<HTMLDivElement>()
let instance:ECharts|undefined, size:ResizeObserver|undefined
function draw(){
  if(!instance) return
  instance.setOption({
    animation:false, color:['#127c66','#477abb','#bd8742','#8267aa','#be714a'],
    textStyle:{ fontFamily:'Inter, Noto Sans CJK SC, Microsoft YaHei, sans-serif', color:'#546c68', fontSize:11 },
    tooltip:{trigger:'item', renderMode:'richText', confine:true, backgroundColor:'#173d37', textStyle:{color:'#fff',fontSize:12}},
    ...props.options,
  }, {notMerge:true})
}
onMounted(()=>{
  if(!node.value) return
  instance=init(node.value,undefined,{ renderer:'canvas' })
  instance.on('click',(p)=>{if(typeof p.dataIndex==='number') emit('select', p.dataIndex)})
  size=new ResizeObserver(()=>instance?.resize())
  size.observe(node.value)
  draw()
})
watch(()=>props.options, draw)
onBeforeUnmount(()=>{size?.disconnect(); instance?.dispose()})
</script>
<template><div ref="node" class="chart-canvas" role="img" :aria-label="description"></div></template>
