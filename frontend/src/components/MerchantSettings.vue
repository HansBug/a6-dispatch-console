<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import Button from 'primevue/button'
import Card from 'primevue/card'
import { Palette } from '@lucide/vue'
import {
  colorsSchema,
  control,
  ControlError,
  errorText,
  isAdmin,
  signedIn,
  type ColorDirectory,
} from '../control'
import { configureMerchantColors } from '../merchantVisuals'
import LoadState from './LoadState.vue'
import ReadFailure from './ReadFailure.vue'
import type { Registry } from '../portfolioSchema'
const props = defineProps<{ registry: Registry | null; publicBusy: boolean; publicError: boolean }>()
const directory = ref<ColorDirectory | null>(null),
  draft = ref<Record<number, string>>({}),
  dirty = ref(false),
  busy = ref(false),
  reading = ref(false),
  readError = ref(''),
  conflict = ref(false)
const error = ref(''),
  notice = ref('')
let seq = 0
function useDirectory(data: ColorDirectory) {
  directory.value = data
  draft.value = Object.fromEntries(data.merchants.map((m) => [m.supplier_id, m.color]))
  dirty.value = false
  configureMerchantColors(data)
}
async function read() {
  const turn = ++seq
  reading.value = !!signedIn.value
  readError.value = ''
  if (!signedIn.value) {
    const result = colorsSchema.safeParse(props.registry?.global?.colors)
    if (result.success) useDirectory(result.data)
    else directory.value = null
    return result.success
  }
  try {
    const data = await control('workspace/merchant-colors', 'GET', undefined, colorsSchema)
    if (turn !== seq) return false
    useDirectory(data)
    return true
  } catch (e) {
    if (turn === seq) readError.value = errorText(e)
    return false
  } finally {
    if (turn === seq) reading.value = false
  }
}
watch(
  () => [signedIn.value?.id, signedIn.value?.role],
  () => {
    directory.value = null
    draft.value = {}
    dirty.value = false
    conflict.value = false
    error.value = ''
    notice.value = ''
    void read()
  },
  { immediate: true },
)
watch(
  () => props.registry?.global?.colors,
  () => {
    if (!signedIn.value && !dirty.value) void read()
  },
)
const sorted = computed(() =>
  [...(directory.value?.merchants ?? [])].sort(
    (a, b) => Number(b.selected) - Number(a.selected) || a.supplier_id - b.supplier_id,
  ),
)
function set(id: number, value: string) {
  draft.value = { ...draft.value, [id]: value }
  dirty.value = true
  notice.value = ''
}
const changes = computed(() =>
  sorted.value.flatMap((m) =>
    draft.value[m.supplier_id]?.toLowerCase() !== m.color.toLowerCase()
      ? [{ supplier_id: m.supplier_id, color: draft.value[m.supplier_id] }]
      : [],
  ),
)
async function rebase() {
  const pending = changes.value
  if (!(await read())) return
  for (const m of pending)
    if (directory.value?.merchants.some((r) => r.supplier_id === m.supplier_id)) set(m.supplier_id, m.color)
  conflict.value = false
  error.value = '已读取最新登记表并保留颜色草稿。'
}
async function save() {
  if (!isAdmin.value || !directory.value || busy.value || !changes.value.length || conflict.value) return
  busy.value = true
  error.value = ''
  try {
    const data = await control(
      'workspace/merchant-colors',
      'PUT',
      { expected_revision: directory.value.revision, merchants: changes.value },
      colorsSchema,
    )
    useDirectory(data)
    notice.value = '商户颜色已保存。'
  } catch (e) {
    error.value = errorText(e)
    if (e instanceof ControlError && e.status === 409) conflict.value = true
  } finally {
    busy.value = false
  }
}
</script>
<template>
  <Card class="surface-card"
    ><template #title
      ><div class="small-section-head">
        <div>
          <h2>商户颜色</h2>
          <p>入选商户在所有模型使用同一登记颜色。未入选挂牌统一显示为灰色。</p>
        </div>
        <Palette :size="20" /></div
    ></template>
    <template #content
      ><p v-if="error" class="notice notice-danger" role="alert">
        {{ error }}
        <Button v-if="conflict" :disabled="reading || busy" outlined size="small" @click="rebase">{{
          reading ? '正在载入最新版本…' : '载入最新版本并保留草稿'
        }}</Button>
      </p>
      <p v-if="notice" class="notice good-notice" role="status">{{ notice }}</p>
      <ReadFailure
        v-if="readError"
        label="商户颜色登记表读取失败"
        :note="readError"
        @retry="conflict ? rebase() : read()"
      />
      <LoadState
        v-if="reading || busy"
        :compact="!!directory"
        :label="
          busy
            ? '正在保存商户颜色'
            : conflict
              ? '正在载入最新颜色并保留草稿'
              : directory
                ? '正在更新商户颜色登记表'
                : '正在读取商户颜色登记表'
        "
      />
      <p v-if="!directory && !reading && !readError && !props.publicBusy && !props.publicError" class="muted">
        当前观测未提供商户颜色登记表。
      </p>
      <template v-if="directory">
        <div class="color-registry">
          <div v-for="m in sorted" :key="m.supplier_id">
            <span
              class="merchant-color-swatch"
              aria-hidden="true"
              :style="{ backgroundColor: m.selected ? draft[m.supplier_id] : directory.neutral }"
            ></span>
            <div>
              <b>S{{ m.supplier_id }}</b
              ><small>{{ m.selected ? '全局入选' : '历史配色' }}</small>
            </div>
            <input
              v-if="isAdmin"
              :value="draft[m.supplier_id]"
              :aria-label="'S' + m.supplier_id + ' 商户颜色'"
              type="color"
              @input="set(m.supplier_id, ($event.target as HTMLInputElement).value)"
            />
            <code>{{ draft[m.supplier_id] }}</code>
          </div>
        </div>
        <div class="form-actions">
          <small>登记版本 {{ directory.revision }}</small
          ><Button
            v-if="isAdmin"
            :loading="busy"
            :disabled="!changes.length || conflict || reading || busy"
            @click="save"
            >{{ busy ? '正在保存颜色…' : '保存商户颜色' }}</Button
          >
        </div></template
      ></template
    ></Card
  >
</template>
