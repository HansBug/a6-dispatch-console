<script setup lang="ts">
import type { Component } from 'vue'
defineProps<{ label:string; value:string; detail:string; icon:Component; unit?:string; tone?:string }>()
</script>
<template><article class="stat-card" :class="tone"><div class="stat-top"><span>{{ label }}</span><component :is="icon" class="stat-icon" aria-hidden="true" /></div><div class="stat-number">{{ value }}<span v-if="unit">{{ unit }}</span></div><p>{{ detail }}</p></article></template>
