<script setup lang="ts">
import { onBeforeUnmount, ref } from 'vue'
import Button from 'primevue/button'
import Card from 'primevue/card'
import InputText from 'primevue/inputtext'
import { KeyRound, LogOut, ShieldCheck } from '@lucide/vue'
import { changePassword, errorText, roleNames, signedIn, signOut } from '../control'
import LoadState from '../components/LoadState.vue'
const old = ref(''),
  next = ref(''),
  confirm = ref('')
const busy = ref(false),
  progress = ref(''),
  error = ref(''),
  notice = ref('')
function clearSecrets() {
  old.value = ''
  next.value = ''
  confirm.value = ''
}
async function act(action: 'logout' | 'password') {
  if (busy.value) return
  busy.value = true
  progress.value = action === 'logout' ? '正在退出当前会话' : '正在更新账号密码'
  error.value = ''
  notice.value = ''
  try {
    if (action === 'logout') {
      await signOut()
      notice.value = '已退出当前账号。'
    }
    if (action === 'password') {
      if (next.value !== confirm.value) throw new Error('两次输入的新密码不一致。')
      await changePassword(old.value, next.value)
      notice.value = '密码已更新。'
    }
  } catch (e) {
    error.value = errorText(e)
  } finally {
    busy.value = false
    clearSecrets()
  }
}
onBeforeUnmount(clearSecrets)
</script>
<template>
  <div class="workspace-stack admin-workspace">
    <LoadState v-if="busy" :label="progress" compact />
    <p v-if="error" class="notice notice-danger" role="alert">{{ error }}</p>
    <p v-if="notice" class="notice good-notice" role="status">{{ notice }}</p>
    <template v-if="signedIn"
      ><Card class="surface-card account-card"
        ><template #title
          ><div class="small-section-head">
            <div>
              <h2>{{ signedIn.username }}</h2>
              <p>{{ roleNames[signedIn.role] }} · 当前会话</p>
            </div>
            <ShieldCheck :size="22" /></div
        ></template>
        <template #content
          ><div class="account-links">
            <a class="tiny-link" href="#settings">模型与商户设置 →</a
            ><a v-if="signedIn.role === 'admin'" class="tiny-link" href="#users">管理用户 →</a
            ><Button
              outlined
              severity="secondary"
              :disabled="busy"
              :loading="busy && progress.includes('退出')"
              @click="act('logout')"
              ><LogOut :size="15" />{{ busy && progress.includes('退出') ? '正在退出…' : '退出登录' }}</Button
            >
          </div></template
        ></Card
      >
      <Card class="surface-card account-card"
        ><template #title
          ><div class="small-section-head">
            <div>
              <h2>更改密码</h2>
              <p>使用 12–128 个字符的新密码。</p>
            </div>
            <KeyRound :size="20" /></div
        ></template>
        <template #content
          ><form class="settings-form" @submit.prevent="act('password')">
            <label
              >当前密码<InputText
                v-model="old"
                required
                type="password"
                autocomplete="current-password"
                maxlength="128" /></label
            ><label
              >新密码<InputText
                v-model="next"
                required
                type="password"
                autocomplete="new-password"
                minlength="12"
                maxlength="128" /></label
            ><label
              >确认新密码<InputText
                v-model="confirm"
                required
                type="password"
                autocomplete="new-password"
                minlength="12"
                maxlength="128"
            /></label>
            <div>
              <Button
                type="submit"
                :disabled="busy"
                :loading="busy && progress.includes('密码')"
                :label="busy && progress.includes('密码') ? '正在更新密码…' : '更新密码'"
              />
            </div></form></template></Card
    ></template>
  </div>
</template>
