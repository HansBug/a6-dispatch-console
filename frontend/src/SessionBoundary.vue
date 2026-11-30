<script setup lang="ts">
import { onBeforeUnmount, onMounted } from 'vue'
import App from './App.vue'
import LoadState from './components/LoadState.vue'
import ReadFailure from './components/ReadFailure.vue'
import { checkSession, sessionError, signedIn } from './control'

let heartbeat = 0
function conceal() {
  document.documentElement.style.visibility = 'hidden'
}
async function confirmVisible() {
  if (document.hidden) return
  await checkSession()
  if (!document.hidden && (signedIn.value || sessionError.value))
    document.documentElement.style.visibility = ''
}
function visibilityChanged() {
  if (document.hidden) conceal()
  else void confirmVisible()
}
function restored(event: PageTransitionEvent) {
  if (event.persisted) location.reload()
}
function sessionChanged(event: StorageEvent) {
  if (event.key === 'a6-workspace-session-change') {
    conceal()
    location.reload()
  }
}
onMounted(() => {
  void checkSession()
  heartbeat = window.setInterval(() => {
    if (!document.hidden) void checkSession(true)
  }, 60000)
  window.addEventListener('pagehide', conceal)
  window.addEventListener('pageshow', restored)
  window.addEventListener('storage', sessionChanged)
  document.addEventListener('visibilitychange', visibilityChanged)
})
onBeforeUnmount(() => {
  window.clearInterval(heartbeat)
  window.removeEventListener('pagehide', conceal)
  window.removeEventListener('pageshow', restored)
  window.removeEventListener('storage', sessionChanged)
  document.removeEventListener('visibilitychange', visibilityChanged)
})
</script>

<template>
  <App v-if="signedIn && !sessionError" :key="signedIn.id" />
  <main v-else class="workspace-boot">
    <ReadFailure v-if="sessionError" label="登录状态读取失败" :note="sessionError" @retry="confirmVisible" />
    <LoadState v-else label="正在核验工作区会话" />
  </main>
</template>
