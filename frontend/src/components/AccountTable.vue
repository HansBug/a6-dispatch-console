<script setup lang="ts">
import SellerMark from './SellerMark.vue'
import { computed, ref } from 'vue'
import { ElOption, ElSelect } from 'element-plus/es/components/select/index'
import { numberText, keyLimit, slotLimit, pct, usd, label, shortSeller, supplierColor, officialUrl } from '../presentation'
import type { Insights, Overview } from '../schema'
const props=defineProps<{data:Overview;insights?:Insights|null}>()
const emit=defineEmits<{ merchant:[id:number] }>()
const merchantUrls=computed(()=>new Map(props.insights?.decision.accounts.map(a=>[a.supplier_id, officialUrl(a.merchant_url)])??[]))
const sort=ref<'effective_share'|'busy'|'attempts'|'spend_usd'>('effective_share')
const rows=computed(()=>[...props.data.merchants].sort((a,b)=>(b[sort.value]??-1)-(a[sort.value]??-1)||a.supplier_id-b.supplier_id))
</script>
<template>
<section class="panel"><div class="panel-heading"><div><h2>商户与原生账号</h2><p>固定 A6 渠道 · 目标份额取自当前原生回读，实测份额按所选窗口内的新会话首派统计</p></div><el-select v-model="sort" class="compact-select" size="small" aria-label="账号排序"><el-option label="按生效份额" value="effective_share"/><el-option label="按实时占用" value="busy"/><el-option label="按派单数" value="attempts"/><el-option label="按已结算金额" value="spend_usd"/></el-select></div>
<div class="table-scroll"><table><thead><tr><th>商户</th><th>A6 渠道</th><th>原生账号</th><th>配置份额</th><th>当前首派目标</th><th>实测新首派</th><th>在途 / 上限</th><th>完成 / 已知结果</th><th>已对账采购费</th><th>A6 Key 计量</th><th>角色 / 准入</th></tr></thead>
<tbody><tr v-for="m in rows" :key="m.account_id"><td><button class="seller-btn" @click="emit('merchant',m.supplier_id)"><SellerMark :id="m.supplier_id"/>{{ shortSeller(m.supplier_id) }}</button> <a v-if="merchantUrls.get(m.supplier_id)" class="table-external" :aria-label="shortSeller(m.supplier_id)+' A6 商户报价（新窗口）'" title="A6 商户报价（新窗口）" :href="merchantUrls.get(m.supplier_id)!" target="_blank" rel="noopener noreferrer">↗</a></td><td>{{ m.channel_id }}</td><td>#{{ m.account_id }}</td><td>{{ pct(m.share) }}</td><td><span class="share-meter"><span :style="{width:pct(m.effective_share),background:supplierColor(m.supplier_id)}"></span></span>{{ pct(m.effective_share) }}</td><td>{{ pct(m.observed_new_share) }}<small class="cell-sub">{{ numberText(m.native_new_attempts) }} 笔</small></td><td>{{ numberText(m.busy) }} / {{ slotLimit(m.concurrency) }}</td><td>{{ numberText(m.completed) }} / {{ numberText(m.outcome_samples) }}<small class="cell-sub">共 {{ numberText(m.attempts) }} 笔派单</small></td><td>{{ usd(m.spend_usd) }}</td><td>{{ keyLimit(m.a6_quota) }}</td><td>{{ label(m.role ?? m.selection_state) }}<small v-if="m.exclusion_reasons?.length" class="cell-sub">{{ m.exclusion_reasons.map(label).join('、') }}</small><small v-if="m.schedulable===false"> · 暂停</small></td></tr></tbody></table></div>
<p v-if="!rows.length" class="empty">原生账号清单待核验</p></section>
</template>
