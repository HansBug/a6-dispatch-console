import { computed, onBeforeUnmount, onMounted, ref, shallowRef, watch, type Ref } from 'vue'
import type { ZodType, output } from 'zod'
import type { Hours } from './schema'
import { detailSchema, registrySchema, type PoolDetail, type Registry } from './portfolioSchema'
import { configureMerchantColors } from './merchantVisuals'
import { requireSignIn } from './control'
import type { Route } from './navigation'

class ObservationError extends Error {
  constructor(readonly status: number) { super('HTTP ' + status) }
}
async function read<S extends ZodType>(path: string, schema: S, signal: AbortSignal): Promise<output<S>> {
  const res = await fetch(path, { method: 'GET', credentials: 'same-origin', cache: 'no-store', redirect: 'error', signal })
  if (res.status === 401 && !signal.aborted) requireSignIn()
  if (!res.ok) throw new ObservationError(res.status)
  const parsed = schema.safeParse(await res.json())
  if (!parsed.success) throw new Error('接口格式待核验')
  return parsed.data
}
function message(error: unknown) {
  if (error instanceof Error && ['AbortError', 'TimeoutError'].includes(error.name)) return '读取超时'
  if (error instanceof TypeError) return '本地数据服务未连接'
  return error instanceof Error ? error.message : '服务连接失败'
}
const hasNative = (m: Registry['models'][number]) => m.group_id != null && m.native_status !== 'not_onboarded'
export function useFeed(route: Ref<Route>) {
  const hours = ref<Hours>(24),
    registry = shallowRef<Registry | null>(null),
    details = shallowRef(new Map<string, PoolDetail>())
  const errors = ref({ registry: '', detail: '' }),
    loading = ref(true),
    auto = ref(true)
  const selected = computed(() => (route.value.model ? (details.value.get(route.value.model) ?? null) : null))
  const visibleWindow = computed(() =>
    route.value.section === 'model' ? (selected.value?.hours ?? null) : (registry.value?.hours ?? null),
  )
  let turn = 0,
    active: AbortController | undefined,
    timer = 0
  async function refresh() {
    const seq = ++turn,
      h = hours.value,
      currentRoute = route.value
    active?.abort()
    const controller = new AbortController()
    active = controller
    const timeout = window.setTimeout(() => controller.abort(), 30000)
    loading.value = true
    errors.value = { registry: '', detail: '' }
    const problems = { registry: '', detail: '' }
    async function loadRegistry() {
      try {
        const data = await read('/api/models?hours=' + h, registrySchema, controller.signal)
        if (data.hours !== h) throw new Error('登记表时间窗不一致')
        return data
      } catch (err) {
        problems.registry = message(err)
        return null
      }
    }
    async function loadModel(id: string) {
      try {
        const data = await read(
          '/api/model?' + new URLSearchParams({ model: id, hours: String(h) }),
          detailSchema,
          controller.signal,
        )
        if (
          data.model !== id ||
          data.hours !== h ||
          [data.overview, data.insights, data.market].some((s) => s && s.model !== id)
        )
          throw new Error('模型或时间窗口不一致')
        return data
      } catch (err) {
        // A newly registered model can have a plan before its first observer snapshot.
        if (!(err instanceof ObservationError && err.status === 404))
          problems.detail = id + ' · ' + message(err)
        return null
      }
    }
    let result: Registry | null = null
    let models: (PoolDetail | null)[] = []
    try {
      if (currentRoute.model) {
        const [r, m] = await Promise.all([loadRegistry(), loadModel(currentRoute.model)])
        result = r
        models = [m]
      } else {
        result = await loadRegistry()
        if (seq !== turn) return
        if (result && ['ledger', 'pressure', 'infrastructure'].includes(currentRoute.section))
          models = await Promise.all(result.models.filter(hasNative).map((m) => loadModel(m.model)))
      }
      if (seq !== turn) return
      errors.value = problems
      // Publish related windows together. A partial refresh cannot mix native facts from two timeframes.
      if (!result) return
      const registered =
        currentRoute.model &&
        [...result.models, ...(result.archived_models ?? [])].some((m) => m.model === currentRoute.model)
      if (models.some((m) => !m) && (!currentRoute.model || registered)) {
        if (!registry.value) {
          registry.value = result
          configureMerchantColors(result.global?.colors)
        }
        return
      }
      if (currentRoute.model && !registered) errors.value.detail = ''
      const next = new Map(details.value)
      for (const m of models) {
        if (m) next.set(m.model, m)
      }
      details.value = next
      registry.value = result
      configureMerchantColors(result.global?.colors)
      for (const m of models) {
        if (m?.colors) configureMerchantColors(m.colors)
      }
    } finally {
      window.clearTimeout(timeout)
      if (seq === turn) loading.value = false
    }
  }
  function visibleRefresh() {
    if (auto.value && !document.hidden && !loading.value) void refresh()
  }
  watch(
    () => [hours.value, route.value.model, route.value.section],
    () => {
      void refresh()
    },
    { flush: 'sync' },
  )
  onMounted(() => {
    void refresh()
    timer = window.setInterval(visibleRefresh, 30000)
    document.addEventListener('visibilitychange', visibleRefresh)
  })
  onBeforeUnmount(() => {
    ++turn
    active?.abort()
    window.clearInterval(timer)
    document.removeEventListener('visibilitychange', visibleRefresh)
  })
  return { hours, registry, details, selected, visibleWindow, errors, loading, auto, refresh }
}
