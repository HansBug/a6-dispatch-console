<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import Button from 'primevue/button'
import Card from 'primevue/card'
import Checkbox from 'primevue/checkbox'
import Dialog from 'primevue/dialog'
import InputText from 'primevue/inputtext'
import Select from 'primevue/select'
import { UserPlus } from '@lucide/vue'
import {
  checkSession,
  control,
  errorText,
  isAdmin,
  roleNames,
  roles,
  signedIn,
  userResult,
  usersSchema,
  type User,
  type Role,
} from '../control'
import LoadState from '../components/LoadState.vue'
import ReadFailure from '../components/ReadFailure.vue'
import { timeText } from '../presentation'
const rows = ref<User[]>([]),
  error = ref(''),
  ok = ref(''),
  busy = ref(false),
  reading = ref(false),
  loaded = ref(false),
  readError = ref(''),
  dialog = ref(false)
const picked = ref<User | null>(null),
  name = ref(''),
  pass = ref(''),
  role = ref<Role>('viewer'),
  active = ref(true)
const options = roles.map((id) => ({ id, label: roleNames[id] }))
let seq = 0
async function reload() {
  const turn = ++seq
  reading.value = isAdmin.value
  readError.value = ''
  if (!isAdmin.value) return
  try {
    const r = await control('admin/users', 'GET', undefined, usersSchema)
    if (turn === seq) {
      rows.value = r.users
      loaded.value = true
    }
  } catch (e) {
    if (turn === seq) readError.value = errorText(e)
  } finally {
    if (turn === seq) reading.value = false
  }
}
watch(
  () => [signedIn.value?.id, signedIn.value?.role],
  () => {
    rows.value = []
    loaded.value = false
    dialog.value = false
    void reload()
  },
  { immediate: true },
)
function open(row: User | null) {
  picked.value = row
  name.value = row?.username ?? ''
  pass.value = ''
  role.value = row?.role ?? 'viewer'
  active.value = row?.active ?? true
  error.value = ''
  ok.value = ''
  dialog.value = true
}
async function save() {
  if (!isAdmin.value || busy.value) return
  busy.value = true
  error.value = ''
  try {
    const target = picked.value
    const data = {
      role: role.value,
      ...(target ? { active: active.value } : { username: name.value.trim() }),
      ...(pass.value ? { password: pass.value } : {}),
    }
    await control(
      target ? 'admin/users/' + encodeURIComponent(target.id) : 'admin/users',
      target ? 'PATCH' : 'POST',
      data,
      userResult,
    )
    dialog.value = false
    ok.value = '用户已保存。'
    if (target && target.id === signedIn.value?.id) await checkSession()
    await reload()
  } catch (e) {
    error.value = errorText(e)
  } finally {
    busy.value = false
    pass.value = ''
  }
}
watch(dialog, (on) => {
  if (!on) pass.value = ''
})
</script>
<template>
  <div class="workspace-stack admin-workspace">
    <div v-if="!isAdmin" class="honest-empty">
      <h2>管理员账号可管理用户</h2>
      <a href="#account" class="tiny-link">前往账号 →</a>
    </div>
    <Card v-else class="surface-card"
      ><template #title
        ><div class="small-section-head">
          <div>
            <h2>工作区用户</h2>
            <p>
              <span v-if="loaded">{{ rows.length }} 个账号 · </span>权限由服务端校验
            </p>
          </div>
          <Button @click="open(null)"><UserPlus :size="16" />添加用户</Button>
        </div></template
      ><template #content
        ><p v-if="error && !dialog" class="notice notice-danger" role="alert">{{ error }}</p>
        <p v-if="ok" class="notice good-notice" role="status">{{ ok }}</p>
        <ReadFailure v-if="readError" label="用户列表读取失败" :note="readError" @retry="reload" />
        <LoadState
          v-if="reading"
          :label="loaded ? '正在更新用户列表' : '正在读取工作区用户列表'"
          :compact="loaded"
        />
        <div v-if="loaded" class="table-scroll">
          <table>
            <thead>
              <tr>
                <th>用户名</th>
                <th>角色</th>
                <th>状态</th>
                <th>创建时间</th>
                <th>操作</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="u in rows" :key="u.id">
                <td>{{ u.username }}</td>
                <td>{{ roleNames[u.role] }}</td>
                <td>{{ u.active ? '已启用' : '已停用' }}</td>
                <td>{{ timeText(u.created_at, 'short') }}</td>
                <td>
                  <Button text size="small" :aria-label="'编辑用户 ' + u.username" @click="open(u)"
                    >编辑</Button
                  >
                </td>
              </tr>
            </tbody>
          </table>
        </div></template
      ></Card
    >
    <Dialog
      v-model:visible="dialog"
      modal
      :closable="!busy"
      :close-on-escape="!busy"
      :header="picked ? '编辑用户' : '添加用户'"
      class="settings-dialog"
      ><form class="settings-form" @submit.prevent="save" :aria-busy="busy">
        <LoadState v-if="busy" compact :label="picked ? '正在保存用户权限与状态' : '正在创建工作区用户'" />
        <p v-if="error" role="alert" class="notice notice-danger">{{ error }}</p>
        <label
          >用户名<InputText
            v-model="name"
            :readonly="!!picked"
            required
            autocomplete="off"
            pattern="[a-z][a-z0-9_.\-]{2,47}"
            maxlength="48"
        /></label>
        <label
          >角色<Select
            v-model="role"
            :options="options"
            option-value="id"
            option-label="label"
            aria-label="用户角色" /></label
        ><label
          >{{ picked ? '重设密码（选填）' : '初始密码'
          }}<InputText
            v-model="pass"
            type="password"
            :required="!picked"
            autocomplete="new-password"
            minlength="12"
            maxlength="128" /></label
        ><label v-if="picked" class="checkbox-field"
          ><Checkbox v-model="active" binary input-id="user-enabled" />启用账号</label
        >
        <div class="form-actions">
          <Button type="button" text severity="secondary" :disabled="busy" @click="dialog = false"
            >取消</Button
          ><Button type="submit" :loading="busy">{{
            busy ? (picked ? '正在保存用户…' : '正在创建用户…') : '保存用户'
          }}</Button>
        </div>
      </form></Dialog
    >
  </div>
</template>
