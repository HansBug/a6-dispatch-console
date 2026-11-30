<script setup lang="ts">
import { computed } from 'vue'
import { ElTag } from 'element-plus/es/components/tag/index'
import { Connection, Odometer, Timer, Wallet } from '@element-plus/icons-vue'
import { timeText, numberText, slotLimit, usd, seconds, label, stateTone, yes, shortSeller } from '../presentation'
import type { Insights, Overview } from '../schema'
import StatCard from '../components/StatCard.vue'
import AllocationChart from '../components/AllocationChart.vue'
import AccountTable from '../components/AccountTable.vue'
const props=defineProps<{data:Overview; insights:Insights|null}>()
const emit=defineEmits<{merchant:[id:number]}>()
const r=computed(()=>props.data.routing), s=computed(()=>props.data.stats)
const rejected=computed(()=>props.data.merchants.filter(m=>m.exclusion_reasons?.length).map(m=>shortSeller(m.supplier_id)+' '+m.exclusion_reasons!.map(label).join('、')).join('；'))
const signals=computed(()=>[
  {name:'A6 决策行情',detail:label(r.value.market_scope),at:r.value.market_asof,state:props.data.availability.scores?.status},
  {name:'Sub2API 配置回读',detail:'原生渠道 '+r.value.channel_id+' · 专组 '+r.value.group_id,at:r.value.native_verified_at??props.data.availability.native?.as_of,state:r.value.native_verified_at?props.data.availability.native?.status:r.value.state==='native_mismatch'?'native_mismatch':'unknown'},
  {name:'健康租约',detail:'检查周期 '+numberText(r.value.health_interval_seconds)+' 秒',at:r.value.health_at,state:props.data.availability.health?.status},
  {name:'账本与回执',detail:'已结算 '+numberText(s.value.settled_receipts)+' / '+numberText(s.value.receipts)+' 笔',at:s.value.window_end,state:props.data.availability.receipts?.status},
])
</script>
<template>
<div class="view-stack">
  <div v-if="r.serving!==true || ['degraded','failover'].includes(r.state)" class="notice" :class="r.state==='halted'?'notice-danger':''" role="status"><strong>{{ label(r.state) }}</strong><span>{{ label(r.reason ?? r.target_basis) }}<template v-if="r.down?.length"> · 受影响商户 {{ r.down.map(shortSeller).join('、') }}</template><template v-if="rejected"> · {{ rejected }}</template></span></div>
  <div class="metrics">
    <StatCard label="上游派单" :value="numberText(s.attempts)" unit="笔" :detail="'完成 '+numberText(s.completed)+' 笔 · 新首派 '+numberText(s.new_attempts)+' 笔'" :icon="Connection"/>
    <StatCard label="首字时间 P50" :value="s.p50_ttft_ms==null?'—':numberText(s.p50_ttft_ms/1000,2)" unit="秒" :detail="'P95 '+seconds(s.p95_ttft_ms)+' · '+numberText(s.ttft_samples)+' 个流式样本'" :icon="Timer"/>
    <StatCard label="A6 已结算采购费" :value="usd(s.spend_usd)" :detail="'已结算 '+numberText(s.settled_receipts)+' / '+numberText(s.receipts)+' 笔回执'" :icon="Wallet"/>
    <StatCard label="Sub2API 实时并发" :value="numberText(s.busy)+' / '+slotLimit(s.slots, s.slots_unlimited)" unit="槽" :detail="data.merchants.length+' 个绑定账号 · 在途 / 配置上限'" :icon="Odometer"/>
  </div>
  <div class="overview-grid">
    <AllocationChart :data="data" @merchant="id=>emit('merchant',id)"/>
    <section class="panel status-panel"><div class="panel-heading"><div><h2>运行状态</h2><p>最近一次采集和原生回读</p></div><el-tag disable-transitions round effect="light" :type="stateTone(r.state)">{{ label(r.state) }}</el-tag></div>
      <ul class="signals"><li v-for="v in signals" :key="v.name"><i :class="'signal-dot '+stateTone(v.state)"></i><div><strong>{{ v.name }}</strong><small>{{ v.detail }}</small></div><div class="signal-read"><time>{{ timeText(v.at,'clock') }}</time><small>{{ label(v.state) }}</small></div></li></ul>
      <div class="panel-foot">采购重算 {{ numberText(r.interval_seconds) }} 秒<a href="#native">配置与历史 →</a></div>
    </section>
  </div>
  <AccountTable :data="data" :insights="insights" @merchant="id=>emit('merchant',id)"/>
  <div class="cover-note"><span>实测业务窗口</span><strong>{{ timeText(s.window_start) }} – {{ timeText(s.window_end) }}</strong><span>{{ yes(s.window_complete,'覆盖完整','部分覆盖') }} · 北京时间</span></div>
</div>
</template>
