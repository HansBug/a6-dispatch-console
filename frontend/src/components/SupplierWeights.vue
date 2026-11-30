<script setup lang="ts">
import { computed } from 'vue'
import { fraction,records,shortSeller } from '../presentation'
import SellerMark from './SellerMark.vue'
const props=defineProps<{rows:unknown}>()
const weights=computed(()=>records(props.rows))
</script>
<template><span v-if="weights.length" class="supplier-weights"><span v-for="(row,i) in weights" :key="i"><SellerMark :id="row.supplier_id"/>{{ shortSeller(row.supplier_id) }} {{ fraction(row.share) }}</span></span><span v-else>—</span></template>
