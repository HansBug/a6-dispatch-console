<script setup lang="ts">
import { computed } from 'vue'
import katex from 'katex'
const props=defineProps<{ expression:string; label:string }>()
const math=computed(()=>katex.renderToString(props.expression,{ displayMode:true, output:'mathml', throwOnError:true, trust:false }))
</script>
<template><div class="formula" :aria-label="label"><span v-html="math"></span></div></template>
