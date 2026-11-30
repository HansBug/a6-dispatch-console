// @vitest-environment jsdom
import { afterEach, expect, test, vi } from 'vitest'
import { mount } from '@vue/test-utils'
import PrimeVue from 'primevue/config'
import { QueryClient, VueQueryPlugin } from '@tanstack/vue-query'
import CatalogSettings from '../src/components/CatalogSettings.vue'
import { signedIn } from '../src/control'
import { allocation, modelRow } from './fixtures/allocation'

const model = 'LongCat-2.0'
const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status })
let writes: Record<string, unknown>[]
let fail = false
let revision = 1
let app: ReturnType<typeof mount> | undefined
let client: QueryClient
function open(role: 'operator' | 'viewer', initial = true) {
  signedIn.value = { id: 7, username: 'planner', role, active: true }
  writes = []
  revision = 1
  fail = false
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  vi.stubGlobal('matchMedia', () => ({ matches: false, addEventListener() {}, removeEventListener() {} }))
  vi.stubGlobal('fetch', async (url: string, opts: RequestInit) => {
    if (url === '/api/workspace/models/validate')
      return json({
        verified: true,
        model: 'First-Model',
        protocol: 'messages',
        vendor: 'anthropic',
        verified_listings: 1,
      })
    if (url !== '/api/workspace/models') return json({}, 404)
    if (opts.method === 'GET')
      return json({
        revision,
        models: [],
        vendors: [
          { key: 'other', label: '其他', color: '#888888' },
          { key: 'anthropic', label: 'Anthropic', color: '#777777' },
        ],
      })
    const body = JSON.parse(String(opts.body))
    writes.push(body)
    if (fail) {
      ++revision
      return json({ error: { code: 'revision_conflict' } }, 409)
    }
    return json({ revision: 2, model: modelRow(model, 'chat'), allocation: allocation(model, 'chat') }, 201)
  })
  app = mount(CatalogSettings, {
    props: { registry: null, addModel: initial },
    global: {
      plugins: [
        [PrimeVue, { unstyled: true }],
        [VueQueryPlugin, { queryClient: client }],
      ],
      stubs: { teleport: true },
    },
  })
  return app
}
afterEach(() => {
  app?.unmount()
  client.clear()
  signedIn.value = null
  vi.unstubAllGlobals()
})
test('one exact input uses server protocol and vendor detection, then opens the returned plan', async () => {
  const page = open('operator')
  await vi.waitFor(() => expect(page.find('input[autocomplete="off"]').exists()).toBe(true))
  await page.get('input[autocomplete="off"]').setValue(model)
  await page.get('form').trigger('submit')
  await vi.waitFor(() => expect(location.hash).toBe('#model/LongCat-2.0/overview'))
  expect(writes).toHaveLength(1)
  expect(writes[0]).toMatchObject({ model, display_name: model, expected_revision: 1 })
  expect(writes[0]).not.toHaveProperty('protocol')
  expect(writes[0]).not.toHaveProperty('vendor')
})
test('a revision conflict keeps the typed model through rebase and resubmits against the new revision', async () => {
  const page = open('operator')
  await vi.waitFor(() => expect(page.find('form').exists()).toBe(true))
  await page.get('input[autocomplete="off"]').setValue(model)
  fail = true
  await page.get('form').trigger('submit')
  await vi.waitFor(() => expect(page.get('[role="alert"]').text()).toContain('配置已被其他人更新'))
  await page.get('[role="alert"] button').trigger('click')
  await vi.waitFor(() => expect(page.get('[role="alert"]').text()).toContain('草稿中的修改已合并'))
  expect((page.get('input[autocomplete="off"]').element as HTMLInputElement).value).toBe(model)
  fail = false
  await page.get('form').trigger('submit')
  await vi.waitFor(() => expect(writes[1]?.expected_revision).toBe(2))
})
test('a viewer following the create link only reads the directory', async () => {
  const page = open('viewer')
  await vi.waitFor(() => expect(page.find('table').exists()).toBe(true))
  expect(page.find('form').exists()).toBe(false)
  expect(writes).toEqual([])
})

test('a role downgrade dismisses an already open model editor', async () => {
  const page = open('operator')
  await vi.waitFor(() => expect(page.find('form').exists()).toBe(true))
  signedIn.value = { ...signedIn.value!, role: 'viewer' }
  await vi.waitFor(() => expect(page.find('form').exists()).toBe(false))
  expect(writes).toEqual([])
})

test('changing the exact model discards the previous proof and its automatically selected vendor', async () => {
  const page = open('operator')
  await vi.waitFor(() => expect(page.find('form').exists()).toBe(true))
  const field = page.get('input[autocomplete="off"]')
  await field.setValue('First-Model')
  await page.get('.model-options summary').trigger('click')
  const verify = page.findAll('button').find((button) => button.text() === '核验型号与协议')
  await verify!.trigger('click')
  await vi.waitFor(() => expect(page.text()).toContain('已核验'))
  await field.setValue(model)
  await page.get('form').trigger('submit')
  await vi.waitFor(() => expect(writes).toHaveLength(1))
  expect(writes[0].model).toBe(model)
  expect(writes[0]).not.toHaveProperty('vendor')
})
