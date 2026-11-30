// @vitest-environment jsdom
import { afterEach, beforeEach, expect, test, vi } from 'vitest'
import { mount } from '@vue/test-utils'
import PrimeVue from 'primevue/config'
import MerchantSettings from '../src/components/MerchantSettings.vue'
import UsersView from '../src/views/UsersView.vue'
import { signedIn, type User } from '../src/control'
import { sellerColor } from '../src/merchantVisuals'

const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status })
const global = {
  plugins: [[PrimeVue, { unstyled: true }]] as [typeof PrimeVue, object][],
  stubs: { teleport: true },
}
let wrapper: ReturnType<typeof mount>
beforeEach(() => {
  signedIn.value = { id: 1, username: 'admin', role: 'admin', active: true }
  vi.stubGlobal('matchMedia', () => ({ addEventListener() {}, removeEventListener() {}, matches: false }))
})
afterEach(() => {
  wrapper?.unmount()
  signedIn.value = null
  vi.unstubAllGlobals()
})

test('creating a viewer reloads the saved account and clears the password input', async () => {
  const users: User[] = [signedIn.value!]
  vi.stubGlobal('fetch', async (url: string, opts: RequestInit) => {
    if (url !== '/api/admin/users') return json({}, 404)
    if (opts.method === 'GET') return json({ users })
    const body = JSON.parse(String(opts.body))
    if (body.username !== 'reader' || body.role !== 'viewer' || !body.password) return json({}, 422)
    const user: User = { id: 2, username: body.username, role: body.role, active: true }
    users.push(user)
    return json({ user }, 201)
  })
  wrapper = mount(UsersView, { global })
  await vi.waitFor(() => expect(wrapper.find('table').exists()).toBe(true))
  await wrapper.get('button').trigger('click')
  await wrapper.get('input[autocomplete="off"]').setValue('reader')
  await wrapper.get('input[type="password"]').setValue('example-test-value')
  await wrapper.get('form').trigger('submit')
  await vi.waitFor(() => expect(wrapper.get('table').text()).toContain('reader'))
  expect(wrapper.get('table').text()).toContain('查看者')
  expect(wrapper.find('input[type="password"]').exists()).toBe(false)
  signedIn.value = { ...signedIn.value!, role: 'operator' }
  await vi.waitFor(() => expect(wrapper.find('table').exists()).toBe(false))
  expect(wrapper.find('button').exists()).toBe(false)
})

test('saving one merchant color uses the shared revision and keeps unselected merchants neutral', async () => {
  const colors = {
    revision: 7,
    neutral: '#999999',
    vendors: [],
    merchants: [
      { supplier_id: 17, selected: true, color: '#123456' },
      { supplier_id: 42, selected: false, color: '#abcdef' },
    ],
  }
  vi.stubGlobal('fetch', async (url: string, opts: RequestInit) => {
    if (url !== '/api/workspace/merchant-colors') return json({}, 404)
    if (opts.method === 'GET') return json(colors)
    const body = JSON.parse(String(opts.body))
    if (body.expected_revision !== 7 || body.merchants.length !== 1 || body.merchants[0].supplier_id !== 17)
      return json({}, 409)
    colors.revision++
    colors.merchants[0].color = body.merchants[0].color
    return json(colors)
  })
  wrapper = mount(MerchantSettings, {
    props: { registry: null, publicBusy: false, publicError: false },
    global,
  })
  await vi.waitFor(() => expect(wrapper.find('input[type=color]').exists()).toBe(true))
  await wrapper.get('input[aria-label="S17 商户颜色"]').setValue('#654321')
  await wrapper.get('button').trigger('click')
  await vi.waitFor(() => expect(wrapper.text()).toContain('商户颜色已保存'))
  expect(sellerColor(17)).toBe('#654321')
  expect(sellerColor(42)).toBe('#999999')
  signedIn.value = { ...signedIn.value!, role: 'viewer' }
  await vi.waitFor(() => expect(wrapper.find('input[type=color]').exists()).toBe(false))
})
