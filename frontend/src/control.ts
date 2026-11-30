import { computed, shallowRef } from 'vue'
import { z } from 'zod'
import { exposureSchema } from './exposure'
import { allocationSchema } from './planSchema'
import { workspace } from './instance.ts'

export const roles = ['viewer', 'operator', 'admin'] as const
export type Role = (typeof roles)[number]
export const roleNames: Record<Role, string> = { viewer: '查看者', operator: '运维员', admin: '管理员' }
const user = z.object({
  id: z.union([z.number().int().positive(), z.string().min(1)]),
  username: z.string(),
  role: z.enum(roles),
  active: z.boolean(),
  created_at: z.string().nullish(),
  updated_at: z.string().nullish(),
})
const workspaceSchema = z.object({
  active_model: z.string().nullish(), group_id: z.number().int().positive().nullish(),
  api_origin: z.string().nullable(), market_origin: z.string().nullable(), native_origin: z.string().nullable(),
})
const session = z.object({ user: user.nullable(), csrf_token: z.string().nullable(), workspace: workspaceSchema.nullish() })
export type User = z.infer<typeof user>
export const usersSchema = z.object({ users: z.array(user) })
export const userResult = z.object({ user })
const key = z.string().min(1)
const modelRow = z.object({
  model: key,
  display_name: key,
  protocol: key,
  exposure: exposureSchema.optional(),
  enabled: z.boolean(),
  vendor: key,
  interval_seconds: z.number().int().positive(),
  ttl_seconds: z.number().int().positive(),
  aliases: z.array(z.string()).default([]),
  archived_at: z.string().nullish(),
  vendor_name: z.string().nullish(),
  official_url: z.string().nullish(),
  group_id: z.number().nullish(),
  channel_id: z.number().nullish(),
  revision: z.number().int(),
})
const vendor = z.object({ key, label: z.string(), color: z.string() })
export const modelsSchema = z.object({
  revision: z.number().int(),
  models: z.array(modelRow),
  archived_models: z.array(modelRow).default([]),
  vendors: z.array(vendor),
})
export const modelResult = z.object({ revision: z.number().int(), model: modelRow, allocation: allocationSchema.optional() })
export const colorsSchema = z.object({
  revision: z.number().int(),
  neutral: z.string(),
  vendors: z.array(vendor),
  merchants: z.array(
    z.object({ supplier_id: z.number().int().positive(), color: z.string(), selected: z.boolean() }),
  ),
})
export type ModelRow = z.infer<typeof modelRow>
export type ModelDirectory = z.infer<typeof modelsSchema>
export type ColorDirectory = z.infer<typeof colorsSchema>
export const signedIn = shallowRef<User | null>(null)
export const sessionReady = shallowRef(false)
export const sessionLoading = shallowRef(true)
export const sessionError = shallowRef('')
let sessionGeneration = 0
let sessionChange: Promise<void> | null = null
export const canEdit = computed(() => signedIn.value?.role === 'operator' || signedIn.value?.role === 'admin')
export const isAdmin = computed(() => signedIn.value?.role === 'admin')
let csrf: string | null = null
export class ControlError extends Error {
  constructor(
    public status: number,
    public code: string,
    message: string,
  ) {
    super(message)
  }
}
const errors: Record<string, string> = {
  revision_conflict: '配置已被其他人更新。请载入最新版本，再检查并提交本次修改。',
  invalid_credentials: '用户名或密码不正确。',
  incorrect_password: '当前密码不正确。',
  login_throttled: '尝试次数过多，请稍后再试。',
  invalid_input: '提交的字段不符合要求，请检查表单。',
  username_conflict: '用户名已存在。',
  last_admin: '至少需要保留一位启用的管理员。',
  forbidden: '当前账号没有此项权限。',
  authentication_required: '请登录后继续。',
  username_taken: '用户名已存在。',
  invalid_csrf: '会话已更新，请重新登录后提交。',
  model_exists: '该精确型号已经登记。',
  upstream_unavailable: '官方市场暂时无法验证该型号，请稍后重试。',
  model_not_found: '当前模型未登记。',
  exposure_conflict: '此模型的开放设置已被更新，请核对最新状态。',
  invalid_model: '精确型号未通过公开市场核验。',
}
export function errorText(reason: unknown) {
  if (reason instanceof Error && ['AbortError', 'TimeoutError'].includes(reason.name))
    return '服务响应超时，请重试。'
  if (reason instanceof TypeError) return '无法连接工作区服务，请重试。'
  return reason instanceof Error ? reason.message : '请求未完成，请重试。'
}
export async function control<S extends z.ZodType>(
  path: string,
  method: 'GET' | 'POST' | 'PATCH' | 'PUT' | 'DELETE',
  body: unknown,
  shape: S,
  signal?: AbortSignal,
): Promise<z.output<S>> {
  const requestSession = sessionGeneration
  const headers: Record<string, string> = { Accept: 'application/json' }
  if (body !== undefined) headers['Content-Type'] = 'application/json'
  if (method !== 'GET' && csrf) headers['X-CSRF-Token'] = csrf
  const response = await fetch('/api/' + path, {
    method,
    credentials: 'same-origin',
    cache: 'no-store',
    redirect: 'error',
    headers,
    body: body === undefined ? undefined : JSON.stringify(body),
    signal: signal ? AbortSignal.any([signal, AbortSignal.timeout(65000)]) : AbortSignal.timeout(65000),
  })
  const raw = await response.json().catch(() => null)
  if (!response.ok) {
    if (response.status === 401 && path !== 'session/login' && requestSession === sessionGeneration) {
      requireSignIn()
    }
    const code = typeof raw?.error?.code === 'string' ? raw.error.code : 'http_' + response.status
    const detail = typeof raw?.error?.message === 'string' ? raw.error.message.slice(0, 350) : ''
    const fallback =
      response.status === 401
        ? '请登录后继续。'
        : response.status === 403
          ? '当前账号没有此项权限。'
          : response.status === 409
            ? errors.revision_conflict
            : '服务请求失败（HTTP ' + response.status + '）。'
    throw new ControlError(response.status, code, errors[code] || detail || fallback)
  }
  const result = shape.safeParse(raw)
  if (!result.success) throw new ControlError(502, 'invalid_response', '接口返回的数据格式待核验。')
  return result.data
}
function setSession(value: z.infer<typeof session>) {
  if (value.workspace) Object.assign(workspace, value.workspace)
  signedIn.value = value.user
  csrf = value.csrf_token
  sessionReady.value = true
  sessionLoading.value = false
  sessionError.value = ''
}
export function requireSignIn() {
  ++sessionGeneration
  setSession({ user: null, csrf_token: null })
  document.documentElement.style.visibility = 'hidden'
  location.replace('/login' + location.hash)
}
export async function checkSession(background = false) {
  if (background && (sessionLoading.value || sessionChange)) return
  if (sessionChange) {
    sessionLoading.value = true
    await sessionChange.catch(() => {})
  }
  const request = ++sessionGeneration
  if (!background) sessionLoading.value = true
  sessionError.value = ''
  try {
    const data = await control('session', 'GET', undefined, session)
    if (request === sessionGeneration) {
      if (data.user) setSession(data)
      else requireSignIn()
    }
  } catch (e) {
    if (request === sessionGeneration) sessionError.value = errorText(e)
  } finally {
    if (request === sessionGeneration) sessionLoading.value = false
  }
}
async function changeSession(request: () => Promise<z.infer<typeof session>>) {
  if (sessionChange) throw new Error('账号操作正在进行，请稍候。')
  const generation = ++sessionGeneration
  sessionLoading.value = false
  const pending = request().then((data) => {
    if (generation === sessionGeneration) setSession(data)
  })
  sessionChange = pending
  try {
    await pending
  } finally {
    if (sessionChange === pending) sessionChange = null
  }
}
export function signOut() {
  return changeSession(async () => {
    await control('session/logout', 'POST', undefined, z.unknown())
    return { user: null, csrf_token: null }
  }).then(() => {
    try { localStorage.setItem('a6-workspace-session-change', String(Date.now())) } catch { /* storage disabled */ }
    requireSignIn()
  })
}
export function changePassword(current_password: string, new_password: string) {
  return changeSession(() => control('session/password', 'POST', { current_password, new_password }, session))
}
