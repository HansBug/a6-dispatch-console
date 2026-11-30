<script setup lang="ts">
import { sellerColor } from '../merchantVisuals'
defineProps<{id:unknown}>()
</script>
<template><span class="seller-marker" aria-hidden="true" :data-supplier-id="id" :style="{backgroundColor:sellerColor(id)}"></span></template>
