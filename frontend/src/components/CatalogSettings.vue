<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { useQueryClient } from '@tanstack/vue-query'
import { allocationKey, catalogKey, useModelDirectory } from '../workspaceQueries'
import { modelHref } from '../navigation'
import { exposureLabel } from '../exposure'
import { z } from 'zod'
import Button from 'primevue/button'
import Card from 'primevue/card'
import Checkbox from 'primevue/checkbox'
import Dialog from 'primevue/dialog'
import InputText from 'primevue/inputtext'
import Select from 'primevue/select'
import { FileCheck2, Plus, SlidersHorizontal } from '@lucide/vue'
import {
  canEdit,
  control,
  ControlError,
  errorText,
  modelResult,
  signedIn,
  type ModelRow,
} from '../control'
import LoadState from './LoadState.vue'
import SellerMark from './SellerMark.vue'
import type { Registry } from '../portfolioSchema'
import { identity, proto, scheduleState } from '../modelDisplay'
import { nativeLink, numberText, officialUrl, timeText } from '../presentation'

const props = defineProps<{ registry: Registry | null; addModel: boolean }>()
const emit = defineEmits<{ changed: [] }>()
const client = useQueryClient()
const catalog = useModelDirectory()
const directory = catalog.data
const reading = catalog.isFetching
const loadError = computed(() => catalog.error.value ? errorText(catalog.error.value) : '')
const load = () => catalog.refetch()
const editing = ref<ModelRow | null>(null),
  open = ref(false)
const archive = ref<ModelRow | null>(null),
  archiveOpen = ref(false)
const revision = ref<number | null>(null),
  conflict = ref(false),
  error = ref(''),
  notice = ref(''),
  busy = ref(false),
  action = ref('')
const preset = () => ({
  model: '',
  display_name: '',
  protocol: 'auto',
  vendor: 'other',
  interval_seconds: 300,
  ttl_seconds: 900,
  aliases: '',
  official_url: '',
  enabled: true,
})
const form = ref(preset())
type Form = ReturnType<typeof preset>
const baseline = ref<Form>(preset())
const protocols = [
  { value: 'auto', name: '自动识别' },
  { value: 'responses', name: 'OpenAI Responses' },
  { value: 'chat', name: 'Chat Completions' },
  { value: 'messages', name: 'Anthropic Messages' },
]
const evidenceSchema = z.object({
  verified: z.literal(true),
  model: z.string(),
  protocol: z.string(),
  observed_at: z.string().nullish(),
  checked_at: z.string().nullish(),
  source_url: z.string().nullish(),
  market_brand: z.string().nullish(),
  vendor: z.string().nullish(),
  verified_listings: z.number().nullish(),
  witness: z.object({ supplier_id: z.number(), channel_id: z.number(), listing_id: z.number() }).nullish(),
})
const verified = ref<z.infer<typeof evidenceSchema> | null>(null)
const needsCheck = computed(
  () => !editing.value || (editing.value.enabled === false && form.value.enabled === true),
)
const valid = computed(
  () =>
    !!verified.value &&
    verified.value.model === form.value.model.trim() &&
    (form.value.protocol === 'auto' || verified.value.protocol === form.value.protocol),
)
watch([() => form.value.model, () => form.value.protocol], () => {
  if (verified.value && !valid.value) {
    if (form.value.vendor === verified.value.vendor) form.value.vendor = 'other'
    verified.value = null
  }
})
const registered = computed(() => directory.value?.models ?? [])
const vendors = computed(() => directory.value?.vendors ?? [])
function values(row: ModelRow): Form {
  return {
    model: row.model,
    display_name: row.display_name,
    protocol: row.protocol,
    vendor: row.vendor,
    interval_seconds: row.interval_seconds,
    ttl_seconds: row.ttl_seconds,
    aliases: row.aliases.join(', '),
    official_url: row.official_url ?? '',
    enabled: row.enabled,
  }
}
function show(row: ModelRow | null) {
  if (!canEdit.value || !directory.value) return
  editing.value = row
  form.value = row ? values(row) : preset()
  baseline.value = { ...form.value }
  revision.value = directory.value.revision
  conflict.value = false
  error.value = ''
  notice.value = ''
  verified.value = null
  open.value = true
}
async function validate() {
  if (!canEdit.value || busy.value) return
  busy.value = true
  action.value = '正在向 A6 核验精确型号与协议'
  error.value = ''
  verified.value = null
  try {
    const model = form.value.model.trim(),
      protocol = form.value.protocol
    const result = await control('workspace/models/validate', 'POST', { model, ...(protocol === 'auto' ? {} : {protocol}) }, evidenceSchema)
    if (result.model !== model || (protocol !== 'auto' && result.protocol !== protocol))
      throw new Error('核验结果与表单型号或协议不一致。')
    if (form.value.model.trim() !== model || form.value.protocol !== protocol) return
    verified.value = result
    if (result.vendor && vendors.value.some((v) => v.key === result.vendor)) form.value.vendor = result.vendor
  } catch (e) {
    error.value = errorText(e)
  } finally {
    busy.value = false
  }
}
function requestArchive(row: ModelRow) {
  if (!canEdit.value || !directory.value) return
  archive.value = row
  revision.value = directory.value.revision
  error.value = ''
  notice.value = ''
  archiveOpen.value = true
}
async function archiveModel() {
  if (!archive.value || revision.value == null || busy.value) return
  busy.value = true
  action.value = '正在归档模型并更新采样计划'
  error.value = ''
  try {
    const result = await control(
      'workspace/models/' + encodeURIComponent(archive.value.model),
      'DELETE',
      { expected_revision: revision.value },
      modelResult,
    )
    notice.value = result.model.display_name + ' 已归档 · 版本 ' + result.revision
    archiveOpen.value = false
    await load()
    emit('changed')
  } catch (e) {
    error.value = errorText(e)
    if (e instanceof ControlError && e.code === 'revision_conflict') {
      await load()
      revision.value = directory.value?.revision ?? null
    }
  } finally {
    busy.value = false
  }
}
function restoreRow(row: ModelRow) {
  show(null)
  form.value = { ...values(row), enabled: true }
  baseline.value = preset()
}
function dto(f: Form) {
  return {
    display_name: f.display_name.trim() || f.model.trim(),
    vendor: f.vendor,
    interval_seconds: Number(f.interval_seconds),
    ttl_seconds: Number(f.ttl_seconds),
    aliases: f.aliases
      .split(/[,，\n]/)
      .map((a) => a.trim())
      .filter(Boolean),
    official_url: f.official_url.trim() || null,
    enabled: f.enabled,
  }
}
function changes(base: Form, edit: Form) {
  const left = dto(base),
    right = dto(edit)
  return Object.fromEntries(
    (Object.keys(left) as Array<keyof typeof left>)
      .filter((k) => JSON.stringify(left[k]) !== JSON.stringify(right[k]))
      .map((k) => [k, right[k]]),
  )
}
async function rebase() {
  const before = baseline.value,
    draft = { ...form.value }
  await load()
  if (!directory.value || loadError.value) {
    error.value = loadError.value || '版本未载入。'
    return
  }
  const fresh = directory.value.models.find((r) => r.model === editing.value?.model)
  if (editing.value && !fresh) {
    error.value = '最新登记表已无此模型。请关闭表单后重新检查。'
    return
  }
  if (!editing.value && directory.value.models.some((r) => r.model === draft.model)) {
    error.value = '该精确型号已被登记。请关闭表单，打开已有配置。'
    return
  }
  if (fresh) {
    const merged = values(fresh)
    for (const k of Object.keys(draft) as Array<keyof Form>) {
      if (draft[k] !== before[k]) Object.assign(merged, { [k]: draft[k] })
    }
    editing.value = fresh
    baseline.value = values(fresh)
    form.value = merged
  }
  revision.value = directory.value.revision
  conflict.value = false
  error.value = '版本已更新。草稿中的修改已合并，请核对后保存。'
}
async function save() {
  if (!canEdit.value || busy.value || revision.value == null || conflict.value) return
  if (form.value.ttl_seconds < form.value.interval_seconds) {
    error.value = '有效期必须大于或等于采样间隔。'
    return
  }
  error.value = ''
  busy.value = true
  action.value = '正在保存模型配置并登记版本'
  try {
    const row = editing.value,
      data = row ? changes(baseline.value, form.value) : dto(form.value)
    if (!row) {
      delete (data as Record<string, unknown>).enabled
      if (form.value.vendor === 'other') delete (data as Record<string, unknown>).vendor
    }
    if (row && Object.keys(data).length === 0) {
      error.value = '当前没有可保存的修改。'
      return
    }
    const key = 'workspace/models' + (row ? '/' + encodeURIComponent(row.model) : '')
    const result = await control(
      key,
      row ? 'PATCH' : 'POST',
      {
        ...data,
        ...(row ? {} : {model: form.value.model.trim()}),
        ...(!row && form.value.protocol !== 'auto' ? {protocol: form.value.protocol} : {}),
        expected_revision: revision.value,
      },
      modelResult,
    )
    if (result.allocation) client.setQueryData(allocationKey(result.model.model), result.allocation)
    if (!row) {
      client.setQueryData(catalogKey(), {
        ...directory.value!, revision: result.revision,
        models: [...(directory.value?.models ?? []).filter(item => item.model !== result.model.model), result.model],
        archived_models: (directory.value?.archived_models ?? []).filter(item => item.model !== result.model.model),
      })
      location.hash = modelHref(result.model.model)
    }
    notice.value = result.model.display_name + ' 的配置已保存 · 版本 ' + result.revision
    open.value = false
    void load()
    emit('changed')
  } catch (e) {
    error.value = errorText(e)
    if (e instanceof ControlError && e.code === 'revision_conflict') conflict.value = true
  } finally {
    busy.value = false
  }
}
// Wait for the catalog revision before opening a form from a direct workspace link.
watch(() => [props.addModel, !!directory.value, canEdit.value], ([requested, ready, editable]) => {
  if (!editable) {
    open.value = false
    archiveOpen.value = false
  } else if (requested && ready && !open.value) {
    show(null)
  }
}, {immediate: true})
watch(open, value => {
  if (!value && props.addModel && location.hash === '#models/new') location.hash = '#portfolio'
})
</script>
<template>
  <Card class="surface-card"
    ><template #title
      ><div class="small-section-head">
        <div>
          <h2>模型登记表</h2>
          <p>
            市场采样计划、厂商归属和模型工作台<span v-if="directory"> · 配置版本 {{ directory.revision }}</span>
          </p>
        </div>
        <Button v-if="canEdit" :disabled="!directory" @click="show(null)"><Plus :size="16" />添加模型</Button
        ><a v-else-if="!signedIn" class="tiny-link" href="#account">登录编辑 →</a>
      </div></template
    >
    <template #content
      ><p v-if="loadError" class="notice notice-danger" role="alert">
        {{ loadError }} <button class="text-button" @click="load">重新读取</button>
      </p>
      <p v-if="notice" class="notice good-notice" role="status">{{ notice }}</p>
      <LoadState
        v-if="reading"
        :label="directory ? '正在更新模型登记表' : '正在读取模型登记表'"
        :compact="!!directory"
      />
      <div v-if="directory || (!signedIn && props.registry)" class="table-scroll">
        <table aria-label="模型登记表">
          <thead>
            <tr>
              <th>型号 / 名称</th>
              <th>厂商</th>
              <th>协议</th>
              <th>开放与采样</th>
              <th>采样间隔 / 有效期</th>
              <th>原生绑定</th>
              <th v-if="canEdit">操作</th>
            </tr>
          </thead>
          <tbody v-if="directory">
            <tr v-for="r in registered" :key="r.model">
              <td>
                <a :href="modelHref(r.model)" class="tiny-link">{{
                  r.display_name
                }}</a
                ><small class="cell-sub">{{ r.model }}</small>
              </td>
              <td>{{ r.vendor_name ?? identity(r.model, r.vendor).vendor }}</td>
              <td>{{ proto(r.protocol) }}</td>
              <td>
                <b>{{ r.exposure ? exposureLabel(r.exposure) : '等待读取' }}</b>
                <small class="cell-sub">{{ r.enabled ? '采样启用' : '采样暂停' }}</small>
              </td>
              <td>
                {{ r.interval_seconds }} / {{ r.ttl_seconds }} 秒<small class="cell-sub">{{
                  scheduleState(props.registry?.models.find((m) => m.model === r.model)?.configuration_status)
                }}</small>
              </td>
              <td>{{ r.group_id ? '分组 #' + r.group_id + ' · 渠道 #' + r.channel_id : '—' }}</td>
              <td v-if="canEdit">
                <Button text size="small" :aria-label="'编辑模型 ' + r.model" @click="show(r)">编辑</Button
                ><Button
                  text
                  size="small"
                  severity="secondary"
                  :aria-label="'归档模型 ' + r.model"
                  @click="requestArchive(r)"
                  >归档</Button
                >
              </td>
            </tr>
          </tbody>
          <tbody v-else>
            <tr v-for="r in props.registry?.models ?? []" :key="r.model">
              <td>
                <a class="tiny-link" :href="modelHref(r.model)">{{
                  r.display_name ?? r.model
                }}</a
                ><small class="cell-sub">{{ r.model }}</small>
              </td>
              <td>{{ identity(r.model, r.vendor ?? r.provider).vendor }}</td>
              <td>{{ proto(r.protocol) }}</td>
              <td>{{ r.enabled === false ? '采样暂停' : '采样启用' }}</td>
              <td>{{ numberText(r.interval_seconds) }} / {{ numberText(r.ttl_seconds) }} 秒</td>
              <td>{{ r.group_id ? '分组 #' + r.group_id : '—' }}</td>
              <td v-if="canEdit">—</td>
            </tr>
          </tbody>
        </table>
      </div>
      <details v-if="directory?.archived_models?.length" class="disclosure">
        <summary>已归档型号（{{ directory.archived_models.length }}）</summary>
        <div v-for="r in directory.archived_models" :key="r.model" class="archive-row">
          <span
            ><a class="tiny-link" :href="modelHref(r.model)">{{
              r.display_name
            }}</a>
            · {{ r.model }}</span
          ><small>{{ timeText(r.archived_at, 'short') }}</small
          ><Button v-if="canEdit" size="small" text @click="restoreRow(r)">重新登记</Button>
        </div>
      </details></template
    ></Card
  >
  <Dialog
    v-model:visible="open"
    modal
    :header="editing ? '编辑模型' : '添加模型'"
    class="settings-dialog wide-dialog"
    :close-on-escape="!busy"
    :closable="!busy"
  >
    <form class="settings-form" @submit.prevent="save" :aria-busy="busy || reading">
      <LoadState v-if="busy || reading" compact :label="busy ? action : '正在载入最新模型配置并保留草稿'" />
      <p v-if="error" role="alert" class="notice" :class="conflict ? '' : 'notice-danger'">
        {{ error }}
        <Button
          v-if="conflict"
          :disabled="busy || reading"
          type="button"
          size="small"
          outlined
          @click="rebase"
          >{{ reading ? '正在载入最新版本…' : '载入最新版本并保留草稿' }}</Button
        >
      </p>
      <div class="form-grid">
        <label
          >精确型号<InputText
            v-model="form.model"
            :readonly="!!editing"
            required
            maxlength="79"
            autocomplete="off"
            spellcheck="false"
            pattern="[A-Za-z0-9][A-Za-z0-9._\-]*" placeholder="使用市场挂牌中的原始大小写" /></label
        ><label
          >协议<Select
            v-model="form.protocol"
            :options="protocols"
            option-label="name"
            option-value="value"
            aria-label="协议"
            :disabled="!!editing"
        /></label>
      </div>
      <details class="model-options" :open="!!editing"><summary>高级设置</summary>
      <div v-if="needsCheck" class="verify-row">
        <Button
          type="button"
          outlined
          :loading="busy && action.includes('核验')"
          :disabled="busy || reading || !form.model.trim()"
          @click="validate"
          ><FileCheck2 :size="16" />{{
            busy && action.includes('核验') ? '正在核验型号与协议…' : '核验型号与协议'
          }}</Button
        >
        <span v-if="valid" class="verify-badge"
          >已核验 · {{ verified?.market_brand ?? '公开挂牌' }} · {{ proto(verified?.protocol) }} · 本页
          {{ numberText(verified?.verified_listings) }} 条匹配</span
        >
      </div>
      <div v-if="valid" class="verify-proof">
        <span>采样 {{ timeText(verified?.observed_at ?? verified?.checked_at, 'short') }}</span
        ><span v-if="verified?.witness"
          ><SellerMark :id="verified.witness.supplier_id" /> S{{ verified.witness.supplier_id }} · 渠道
          {{ verified.witness.channel_id }} · 挂牌 {{ verified.witness.listing_id }}</span
        ><a
          v-if="officialUrl(verified?.source_url)"
          class="tiny-link"
          :href="officialUrl(verified?.source_url)!"
          target="_blank"
          rel="noopener noreferrer"
          >核验来源 ↗</a
        >
      </div>
      <div class="form-grid">
        <label>显示名称<InputText v-model="form.display_name" :required="!!editing" :placeholder="form.model" maxlength="100" /></label
        ><label
          >厂商<Select
            v-model="form.vendor"
            :options="vendors"
            option-label="label"
            option-value="key"
            aria-label="厂商"
            :disabled="!!verified?.vendor || !!editing?.group_id"
        /></label>
        <label
          >市场采样间隔（秒）<input
            v-model.number="form.interval_seconds"
            class="p-inputtext"
            type="number"
            required
            min="30"
            max="86400" /></label
        ><label
          >快照有效期（秒）<input
            v-model.number="form.ttl_seconds"
            class="p-inputtext"
            type="number"
            required
            :min="form.interval_seconds"
            max="259200"
        /></label>
      </div>
      <label>搜索别名（逗号分隔）<InputText v-model="form.aliases" autocomplete="off" /></label
      ><label
        >厂商型号文档<InputText
          v-model="form.official_url"
          type="url"
          placeholder="https://"
          autocomplete="off"
      /></label>
      <template v-if="editing"
        ><label class="checkbox-field"
          ><Checkbox v-model="form.enabled" binary input-id="model-enabled" />启用市场采样</label
        >
        <p v-if="editing.group_id" class="form-note">
          原生分组 #{{ editing.group_id }} · 渠道 #{{ editing.channel_id }}。此处的间隔控制市场采样。
        </p></template
      >
      </details>
      <div class="form-actions">
        <Button type="button" text severity="secondary" :disabled="busy" @click="open = false">取消</Button
        ><Button
          type="submit"
          :loading="busy && action.includes('保存')"
          :disabled="busy || conflict || !form.model.trim()"
          >{{ busy && action.includes('保存') ? '正在保存模型…' : editing ? '保存模型' : '添加模型' }}</Button
        >
      </div>
    </form></Dialog
  >
  <Dialog
    v-model:visible="archiveOpen"
    modal
    header="归档模型"
    class="settings-dialog"
    :closable="!busy"
    :close-on-escape="!busy"
    ><p>
      将 {{ archive?.display_name }}（{{
        archive?.model
      }}）移出当前登记表并停止市场采样。历史快照可按精确型号重新接续。
    </p>
    <LoadState v-if="busy" compact :label="action" />
    <p v-if="error" class="notice notice-danger" role="alert">{{ error }}</p>
    <div class="form-actions">
      <Button text severity="secondary" :disabled="busy" @click="archiveOpen = false">取消</Button
      ><Button severity="danger" :loading="busy" @click="archiveModel">{{
        busy ? '正在归档…' : '确认归档'
      }}</Button>
    </div></Dialog
  >
</template>
