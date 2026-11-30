<script setup lang="ts">
import type { Registry } from '../portfolioSchema'
import CatalogSettings from '../components/CatalogSettings.vue'
import MerchantSettings from '../components/MerchantSettings.vue'
defineProps<{ registry: Registry | null; publicBusy: boolean; publicError: boolean }>()
const emit = defineEmits<{ changed: [] }>()
</script>
<template>
  <div class="workspace-stack admin-workspace">
    <CatalogSettings :registry="registry" @changed="emit('changed')" /><MerchantSettings
      :registry="registry"
      :public-busy="publicBusy"
      :public-error="publicError"
    />
  </div>
</template>
