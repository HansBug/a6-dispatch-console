<script setup lang="ts">
defineProps<{ label: string; note?: string }>()
const emit = defineEmits<{ retry: [] }>()
</script>
<template>
  <div class="load-failure" role="alert">
    <div>
      <strong>{{ label }}</strong
      ><small v-if="note">{{ note }}</small>
    </div>
    <button type="button" @click="emit('retry')">重试</button>
  </div>
</template>
