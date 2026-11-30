<script setup lang="ts">
withDefaults(defineProps<{ label: string; note?: string; compact?: boolean }>(), { compact: false })
</script>
<template>
  <div
    class="load-state"
    :class="{ 'load-compact': compact }"
    role="status"
    aria-live="polite"
    aria-busy="true"
  >
    <span class="load-ring" aria-hidden="true"></span>
    <div>
      <strong>{{ label }}</strong
      ><small v-if="note">{{ note }}</small>
    </div>
  </div>
</template>
<style>
.load-state {
  display: flex;
  align-items: center;
  gap: 15px;
  min-height: 128px;
  padding: 24px clamp(18px, 3vw, 34px);
  border: 1px solid #dfdcef;
  background: linear-gradient(110deg, #f3f1fb, #fff 66%);
  border-radius: 14px;
  color: #494264;
}
.load-state > div {
  min-width: 0;
  display: grid;
  gap: 4px;
}
.load-state strong {
  font-size: 15px;
  font-weight: 650;
  line-height: 1.55;
  overflow-wrap: anywhere;
}
.load-state small {
  font-size: 12px;
  line-height: 1.6;
  color: #656379;
}
.load-ring {
  box-sizing: border-box;
  flex: 0 0 auto;
  width: 23px;
  height: 23px;
  border: 2.5px solid #e2dfef;
  border-top-color: #7463a7;
  border-right-color: #7463a7;
  border-radius: 50%;
  animation: a6-load-turn 0.85s linear infinite;
}
.load-compact {
  min-height: 0;
  padding: 10px 14px;
  gap: 11px;
  border-radius: 9px;
}
.load-compact .load-ring {
  width: 17px;
  height: 17px;
  border-width: 2px;
}
.load-compact strong {
  font-size: 13px;
}
.workspace > .load-state,
.workspace > .load-failure {
  margin: 0 0 14px;
}
.load-failure {
  display: flex;
  align-items: center;
  gap: 12px;
  flex-wrap: wrap;
  padding: 15px 18px;
  border: 1px solid #e3c2bb;
  background: #fdf6f3;
  color: #783926;
  border-radius: 11px;
}
.load-failure > div {
  display: grid;
  gap: 3px;
}
.load-failure small {
  font-size: 12px;
}
.load-failure button {
  margin-inline-start: auto;
  border: 1px solid currentColor;
  color: inherit;
  background: transparent;
  padding: 5px 11px;
  border-radius: 6px;
  cursor: pointer;
}
.pending-drawer.p-drawer {
  width: min(520px, 100%);
}
.top-session-busy {
  display: inline-flex;
  gap: 5px;
  align-items: center;
}
.top-session-busy .load-ring {
  width: 13px;
  height: 13px;
  border-width: 2px;
}
@keyframes a6-load-turn {
  to {
    transform: rotate(360deg);
  }
}
@media (prefers-reduced-motion: reduce) {
  .load-ring {
    animation: none;
  }
}
</style>
