<script setup lang="ts">
import type { Component } from 'vue'
import Card from 'primevue/card'
defineProps<{ label: string; value: string; unit?: string; note: string; icon: Component; tone?: string }>()
</script>
<template>
  <Card class="p-signal" :class="'tone-' + (tone ?? 'blue')"
    ><template #content
      ><div class="signal-label">
        <span>{{ label }}</span
        ><span class="signal-symbol"><component :is="icon" :size="18" :stroke-width="1.8" /></span>
      </div>
      <div class="signal-value">
        {{ value }}<em v-if="unit">{{ unit }}</em>
      </div>
      <small>{{ note }}</small></template
    ></Card
  >
</template>
