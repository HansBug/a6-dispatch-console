// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, test, vi } from 'vitest'
import { mount } from '@vue/test-utils'
import { QueryClient, VueQueryPlugin } from '@tanstack/vue-query'
import PrimeVue from 'primevue/config'
import App from '../src/App.vue'
import { sessionReady, signedIn } from '../src/control'
import { allocation, boundAllocation, modelRow, off, stamp } from './fixtures/allocation'

const id = 'sample-model'
const other = 'another-model'
const plan = allocation(id)
const json = (value: unknown, status = 200) => new Response(JSON.stringify(value), { status })
let snapshot: Record<string, unknown>, second: Record<string, unknown>
let updates: object[]
let allocationFailure = false
let emptyDirectory = false
let observerMissing = false
let detailReads = 0
let colors: Record<string, unknown>
let wrapper: ReturnType<typeof mount> | undefined
let client: QueryClient
function open(model = id) {
  window.location.hash = 'model/' + model + '/overview'
  wrapper = mount(App, {
    global: {
      plugins: [
        [PrimeVue, { unstyled: true }],
        [VueQueryPlugin, { queryClient: client }],
      ],
    },
  })
  return wrapper
}
async function readText(value: string) {
  await vi.waitFor(() => expect(wrapper!.text()).toContain(value), { timeout: 3000 })
}

beforeEach(() => {
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  sessionReady.value = true
  signedIn.value = { id: 7, username: 'operator', active: true, role: 'operator' }
  snapshot = allocation(id)
  second = allocation(other, 'messages')
  updates = []
  allocationFailure = false
  emptyDirectory = false
  observerMissing = false
  detailReads = 0
  colors = {
    revision: 1,
    neutral: '#8899aa',
    vendors: [],
    merchants: [{ supplier_id: 17, color: '#876543', selected: true }],
  }
  window.scrollTo = () => {}
  vi.stubGlobal('fetch', async (path: string, init?: RequestInit) => {
    if (path === '/api/workspace/models')
      return json({
        revision: 1,
        models: emptyDirectory
          ? []
          : [
              { ...modelRow(id), exposure: snapshot.exposure },
              { ...modelRow(other, 'messages'), exposure: second.exposure },
            ],
        vendors: [],
      })
    if (path === '/api/workspace/merchant-colors') return json(colors)
    if (path === '/api/workspace/models/' + id + '/exposure' && init?.method === 'PUT') {
      const body = JSON.parse(String(init.body))
      updates.push(body)
      if (body.expected_version !== 2 || body.desired !== true)
        return json({ error: { code: 'revision_conflict' } }, 409)
      snapshot = { ...snapshot, exposure: { ...off, status: 'pending', desired: true, version: 3 } }
      return json({ exposure: snapshot.exposure })
    }
    if (path === '/api/workspace/models/' + id + '/allocation')
      return allocationFailure ? json({}, 503) : json(snapshot)
    if (path === '/api/workspace/models/' + other + '/allocation') return json(second)
    if (observerMissing && path.startsWith('/api/models?')) return json({ models: [], hours: 24 })
    if (path.startsWith('/api/model?')) {
      detailReads++
      if (observerMissing) return json({}, 404)
    }
    return json({}, 503) // The authenticated workbench must operate while the observer is unavailable.
  })
})
afterEach(() => {
  wrapper?.unmount()
  wrapper = undefined
  client.clear()
  vi.unstubAllGlobals()
  signedIn.value = null
})
describe('authenticated model workbench', () => {
  test('shows merchant shares, source time, measured cost and cache evidence before observer catches up', async () => {
    open()
    await readText('75%')
    const table = wrapper!.get('table[aria-label="预计采购分配"]')
    const first = table.get('tbody tr')
    expect(first.text()).toContain('南方商户')
    for (const value of ['S17', '75%', '$0.005', '22%', '40%', '30%', '20%', '10%'])
      expect(first.text()).toContain(value)
    expect(wrapper!.text()).toContain('2026/01/02 12:30:00')
    expect(wrapper!.text()).toContain('8 笔')
    expect(first.get('[data-supplier-id="17"]').attributes('style')).toContain('rgb(135, 101, 67)')
    expect(wrapper!.find('section[aria-label="当前派单与全市场目标"]').exists()).toBe(false)
  })
  test('keeps the current split serving and compares exact listings with market targets while a key lacks a receipt', async () => {
    snapshot = boundAllocation(id)
    open()
    await readText('当前派单与全市场目标')
    const section = wrapper!.get('section[aria-label="当前派单与全市场目标"]')
    expect(section.text()).toContain('方案 #21 已由网关核验，现有商户继续派单')
    const rows = section.findAll('tbody tr')
    expect(rows).toHaveLength(5)
    const row = (listing: number) => rows.find((entry) => entry.text().includes('挂牌 ' + listing))!
    expect(
      row(11)
        .findAll('td')
        .map((cell) => cell.text()),
    ).toEqual(['75%', '0%', '派单中'])
    expect(
      row(12)
        .findAll('td')
        .map((cell) => cell.text()),
    ).toEqual(['25%', '30%', '派单中'])
    expect(row(90).text()).toContain('同商户已有可用挂牌')
    expect(row(90).findAll('td')[0].text()).toBe('0%')
    expect(row(31).text()).toContain('备选商户')
    expect(
      row(31)
        .findAll('td')
        .map((cell) => cell.text()),
    ).toEqual(['0%', '45%', '待准备等待准备回执'])
    expect(row(32).text()).toContain('目标备用')
    expect(row(11).get('[data-supplier-id="17"]').attributes('style')).toContain('rgb(135, 101, 67)')
    expect(row(90).get('[data-supplier-id="17"]').attributes('style')).toContain('rgb(135, 101, 67)')
    expect(row(31).get('[data-supplier-id="63"]').attributes('style')).toContain('rgb(136, 153, 170)')
    expect(wrapper!.text()).not.toContain('enrollment_pending')
  })
  test('shows a preparation receipt only for the confirmed run and the exact supplier/channel/listing', async () => {
    const bound = boundAllocation(id)
    const [candidate, standby] = bound.latest.plan.enrollment_targets
    const exposure = {
      ...bound.exposure,
      enrollment_plan_id: 20,
      enrollment: [
        { ...candidate, state: 'ready', reason: null, checked_at: stamp },
        { ...standby, channel_id: standby.channel_id + 1, state: 'ready', reason: null, checked_at: stamp },
        { ...standby, state: 'pending', reason: 'issuance_unconfirmed', checked_at: stamp },
      ],
    }
    snapshot = { ...bound, exposure: { ...exposure, status: 'pending', applied_plan_id: 20 } }
    open()
    await readText('当前派单与全市场目标')
    const section = wrapper!.get('section[aria-label="当前派单与全市场目标"]')
    expect(section.text()).toContain('最近核验的派单方案为 #20')
    expect(section.text()).toContain('本轮可派份额')
    expect(section.text()).not.toContain('派单中')
    expect(section.text()).not.toContain('已核验，待下轮计算')
    snapshot = { ...bound, exposure }
    await wrapper!.get('button[aria-label="立即刷新"]').trigger('click')
    await readText('现有商户继续派单')
    expect(section.text()).not.toContain('已核验，待下轮计算')
    snapshot = { ...bound, exposure: { ...exposure, enrollment_plan_id: 21 } }
    await wrapper!.get('button[aria-label="立即刷新"]').trigger('click')
    await readText('已核验，待下轮计算')
    const rows = section.findAll('tbody tr')
    expect(rows.find((row) => row.text().includes('挂牌 31'))!.text()).toContain('已核验，待下轮计算')
    const standbyRow = rows.find((row) => row.text().includes('挂牌 32'))!
    expect(standbyRow.text()).toContain('已发起签发，等待回执')
    expect(standbyRow.text()).toContain('2026/01/02 12:30:00')
    expect(standbyRow.text()).not.toContain('已核验，待下轮计算')
  })
  test('shows recovery-only receipts and incumbent rechecks without presenting a failed attempt as serving', async () => {
    const bound = boundAllocation(id)
    const incumbent = bound.latest.plan.accounts[0]
    const candidate = {
      ...incumbent,
      supplier_id: 91,
      channel_id: 61,
      listing_id: 601,
      share: 0.65,
      enrollment_basis: 'recovery_capacity',
    }
    const recovery = {
      model: id,
      protocol: 'responses',
      scope: 'bound_pool',
      enrollment_targets: [candidate],
      binding_rechecks: [incumbent],
    }
    const analysis = bound.latest.evidence.analysis
    const latest = {
      ...bound.latest,
      id: 22,
      plan: null,
      status: 'infeasible',
      reason: 'no_tradeable_bound_capacity',
      evidence: {
        ...bound.latest.evidence,
        analysis: {
          ...analysis,
          executable: { ...analysis.executable, feasible: false, accounts: [] },
          ...recovery,
          recovery,
        },
      },
    }
    snapshot = {
      ...bound,
      status: 'infeasible',
      latest,
      exposure: {
        ...bound.exposure,
        applied_plan_id: 21,
        enrollment_plan_id: 22,
        status: 'pending',
        enrollment: [{ ...candidate, state: 'ready', checked_at: stamp, reason: null }],
      },
    }
    open()
    await readText('本轮方案 #22 没有可派容量')
    const section = wrapper!.get('section[aria-label="当前派单与全市场目标"]')
    expect(section.text()).toContain('最近核验的派单方案为 #21')
    expect(section.text()).not.toContain('派单中')
    const rows = section.findAll('tbody tr')
    const recoveryRow = rows.find((row) => row.text().includes('挂牌 601'))!
    expect(recoveryRow.text()).toContain('恢复容量候选')
    expect(recoveryRow.text()).toContain('已核验，待下轮计算')
    expect(
      recoveryRow
        .findAll('td')
        .slice(0, 2)
        .map((cell) => cell.text()),
    ).toEqual(['0%', '0%'])
    expect(rows.find((row) => row.get('th').text().includes('挂牌 11'))!.text()).toContain('原绑定待复核')
    const recovering = snapshot.exposure as Record<string, unknown>
    snapshot = {
      ...snapshot,
      exposure: { ...recovering, applied_plan_id: null, effective: null, status: 'error' },
    }
    await wrapper!.get('button[aria-label="立即刷新"]').trigger('click')
    await readText('网关当前派单状态待核验')
    expect(section.text()).toContain('已核验，待下轮计算')
    expect(section.text()).not.toContain('派单中')
    snapshot = {
      ...snapshot,
      exposure: {
        ...recovering,
        gate_enabled: true,
        applied_plan_id: null,
        effective: null,
        status: 'error',
      },
    }
    await wrapper!.get('button[aria-label="立即刷新"]').trigger('click')
    await readText('网关开关已开启，派单能力待核验')
    expect(section.text()).not.toContain('网关最近回读为已开放')
    snapshot = {
      ...snapshot,
      exposure: { ...recovering, applied_plan_id: null, effective: false, status: 'error' },
    }
    await wrapper!.get('button[aria-label="立即刷新"]').trigger('click')
    await readText('网关最近回读为已关闭')
    expect(section.text()).not.toContain('现有商户继续派单')
  })
  test('shows a partially prepared first opening as dispatchable only until the exact gateway acknowledgment', async () => {
    const bound = boundAllocation(id)
    Object.assign(bound.latest.evidence.analysis.executable, { bootstrap_pending: true })
    snapshot = { ...bound, exposure: { ...off, desired: true, status: 'pending' } }
    open()
    await readText('网关最近回读为已关闭')
    const section = wrapper!.get('section[aria-label="当前派单与全市场目标"]')
    expect(section.text()).toContain('本轮方案 #21 等待网关核验')
    expect(section.text()).toContain('本轮可派份额')
    expect(section.text()).not.toContain('派单中')
    snapshot = bound
    await wrapper!.get('button[aria-label="立即刷新"]').trigger('click')
    await readText('现有商户继续派单')
  })
  test('writes the versioned desire for one model and waits for confirmed effective state', async () => {
    open()
    await readText('未开放')
    const switcher = wrapper!.get('[role="switch"][aria-label="向 Sub2API 开放"]')
    await switcher.trigger('click')
    await readText('发布中')
    expect(updates).toEqual([{ desired: true, expected_version: 2 }])
    expect(wrapper!.text()).not.toContain('已生效')
    expect(switcher.attributes('aria-checked')).toBe('true')
    snapshot = {
      ...snapshot,
      exposure: {
        ...off,
        status: 'on',
        desired: true,
        effective: true,
        version: 3,
        applied_plan_id: 21,
        group_id: 8,
        channel_id: 9,
      },
    }
    await wrapper!.get('button[aria-label="立即刷新"]').trigger('click')
    await readText('已生效')
    window.location.hash = 'model/' + other + '/overview'
    window.dispatchEvent(new Event('hashchange'))
    await readText('未开放')
    expect(wrapper!.get('[role="switch"][aria-label="向 Sub2API 开放"]').attributes('aria-checked')).toBe(
      'false',
    )
  })
  test('keeps failed closing desire and last confirmed open state distinct for a viewer', async () => {
    signedIn.value = { ...signedIn.value!, role: 'viewer' }
    snapshot = {
      ...snapshot,
      exposure: { ...off, desired: false, effective: true, status: 'error', reason: 'native_write_failed' },
    }
    open()
    await readText('发布失败')
    expect(wrapper!.text()).toContain('最近回读')
    expect(wrapper!.text()).toContain('已开放')
    expect(wrapper!.get('[role="switch"][aria-label="向 Sub2API 开放"]').attributes('disabled')).toBeDefined()
    expect(wrapper!.find('a[href="#models/new"]').exists()).toBe(false)
  })
  test('explains an incompatible gateway and keeps a failed close unconfirmed', async () => {
    snapshot = {
      ...plan,
      exposure: {
        ...off,
        desired: false,
        effective: null,
        checked_at: null,
        status: 'error',
        reason: 'incompatible_gateway',
      },
    }
    open()
    await readText('发布失败')
    const card = wrapper!.get('.exposure-card')
    expect(card.text()).toContain(
      '请升级到支持 Responses、Chat Completions 和 Messages 三种协议采购调度的版本',
    )
    expect(card.text()).toContain('待核验')
    expect(card.text()).not.toContain('incompatible_gateway')
    expect(card.text()).not.toContain('已关闭')
    expect(card.get('[role="switch"]').attributes('aria-checked')).toBe('false')
  })
  test('takes a queued first calculation through read failure and retry without inventing shares', async () => {
    allocationFailure = true
    snapshot = { ...snapshot, status: 'queued', latest: null, last_success: null, history: [] }
    open()
    await readText('采购方案读取失败')
    expect(wrapper!.find('table[aria-label="预计采购分配"]').exists()).toBe(false)
    allocationFailure = false
    await wrapper!.get('button[aria-label="立即刷新"]').trigger('click')
    await readText('等待计算')
    snapshot = plan
    await wrapper!.get('button[aria-label="立即刷新"]').trigger('click')
    await readText('75%')
  })
  test('labels previous shares as historical after the latest calculation becomes infeasible', async () => {
    snapshot = {
      ...snapshot,
      status: 'infeasible',
      latest: {
        id: 22,
        status: 'infeasible',
        calculated_at: stamp,
        reason: 'no_supply',
        plan: null,
        evidence: null,
      },
    }
    open()
    await readText('当前无可行方案')
    expect(wrapper!.text()).toContain('上次可行方案')
    expect(wrapper!.text()).toContain('75%')
  })
  test('uses each catalog readback for card status before native metrics are available', async () => {
    snapshot = {
      ...snapshot,
      exposure: { ...off, desired: true, effective: true, status: 'on', applied_plan_id: 21 },
    }
    open()
    window.location.hash = 'portfolio'
    window.dispatchEvent(new Event('hashchange'))
    await readText('已生效')
    const cards = wrapper!.findAll('.pool-card')
    expect(cards.find((card) => card.text().includes(id))?.text()).toContain('已生效')
    expect(cards.find((card) => card.text().includes(other))?.text()).toContain('未开放')
  })
  test('keeps real metered-only requests visible even when the outcome stream is empty', async () => {
    const latest = allocation(id).latest
    latest.evidence.analysis.telemetry = {
      sample_requests: 0,
      meter_only_requests: 5,
      failed_requests: 0,
      verified_receipts: 0,
      last_sample_at: stamp,
      source: 'native_and_market',
    }
    snapshot = { ...snapshot, latest }
    open()
    await readText('仅计量 5 笔')
    expect(wrapper!.get('[aria-label="近期实测证据"]').text()).toContain('5 笔')
    expect(wrapper!.text()).not.toContain('有 0 笔真实请求')
  })
  test('explains exact-protocol quote absence and keeps a paused model closed', async () => {
    snapshot = {
      ...snapshot,
      status: 'paused',
      latest: {
        id: 22,
        status: 'infeasible',
        calculated_at: stamp,
        reason: 'no_exact_model_protocol_listings',
        plan: null,
        evidence: {},
      },
      last_success: null,
    }
    open()
    await readText('没有匹配此型号和协议的挂牌')
    expect(wrapper!.get('[role="switch"][aria-label="向 Sub2API 开放"]').attributes('disabled')).toBeDefined()
    expect(updates).toEqual([])
  })
  test('withholds both effective publication and data belonging to other model IDs', async () => {
    const different = allocation(other)
    snapshot = { ...snapshot, latest: different.latest }
    open()
    await readText('采购方案读取失败')
    expect(wrapper!.find('table[aria-label="预计采购分配"]').exists()).toBe(false)
    snapshot = {
      ...plan,
      exposure: { ...off, status: 'on', desired: true, effective: null, checked_at: null },
    }
    await wrapper!.get('button[aria-label="立即刷新"]').trigger('click')
    await readText('等待回读')
    expect(wrapper!.text()).not.toContain('已生效')
  })

  test('the empty catalog gives an operator a first-model entry even when the observer fails', async () => {
    emptyDirectory = true
    open()
    window.location.hash = 'portfolio'
    window.dispatchEvent(new Event('hashchange'))
    await readText('还没有登记模型')
    expect(wrapper!.get('.honest-empty a').attributes('href')).toBe('#models/new')
    expect(wrapper!.find('.pool-card').exists()).toBe(false)
  })
  test('a delayed older version cannot reverse a recently saved publication intent', async () => {
    open()
    await readText('未开放')
    await wrapper!.get('[role="switch"][aria-label="向 Sub2API 开放"]').trigger('click')
    await readText('发布中')
    snapshot = { ...snapshot, exposure: off }
    await wrapper!.get('button[aria-label="立即刷新"]').trigger('click')
    await new Promise((resolve) => setTimeout(resolve, 50))
    expect(wrapper!.get('[role="switch"][aria-label="向 Sub2API 开放"]').attributes('aria-checked')).toBe(
      'true',
    )
    expect(wrapper!.text()).toContain('发布中')
  })

  test('a new registered model receives its server-assigned color when the automatic first plan arrives', async () => {
    observerMissing = true
    colors = { revision: 10, neutral: '#8899aa', vendors: [], merchants: [] }
    snapshot = { ...snapshot, status: 'queued', latest: null, last_success: null, history: [] }
    open()
    await readText('等待计算')
    colors = {
      revision: 11,
      neutral: '#8899aa',
      vendors: [],
      merchants: [{ supplier_id: 17, color: '#654321', selected: true }],
    }
    snapshot = plan
    await readText('75%')
    await vi.waitFor(() =>
      expect(
        wrapper!.get('table[aria-label="预计采购分配"] [data-supplier-id="17"]').attributes('style'),
      ).toContain('rgb(101, 67, 33)'),
    )
    expect(detailReads).toBe(0)
  })
  test('retrying a failed publication sends the existing desired state and preserves plan history', async () => {
    snapshot = {
      ...plan,
      exposure: { ...off, desired: true, effective: false, status: 'error', reason: 'native_write_failed' },
      history: [
        ...plan.history,
        {
          id: 19,
          status: 'infeasible',
          calculated_at: '2026-01-01T10:00:00Z',
          reason: 'no_tradeable_capacity',
        },
      ],
    }
    open()
    await readText('重试发布')
    const history = wrapper!.get('.plan-workbench details')
    expect(history.text()).toContain('#19')
    expect(history.text()).toContain('当前无可行方案')
    const retry = wrapper!
      .get('.exposure-card')
      .findAll('button')
      .find((button) => button.text() === '重试发布')
    expect(retry).toBeDefined()
    await retry!.trigger('click')
    await readText('发布中')
    expect(updates).toEqual([{ desired: true, expected_version: 2 }])
    expect(wrapper!.text()).not.toContain('已生效')
  })
  test('an unpublished degraded plan explains its relaxed cap, usable load and single-outage coverage beside shares', async () => {
    const plan = allocation(id)
    const latest = {
      ...plan.latest,
      plan: {
        ...plan.latest.plan,
        continuity_state: 'degraded',
        normal_merchant_cap: 0.35,
        merchant_cap: 0.875,
        requested_forecast_per_hour: 60,
        usable_forecast_per_hour: 48,
        continuity_reasons: [
          'normal_concentration_unattainable',
          'insufficient_evidenced_capacity',
          'full_normal_outage_coverage_unavailable',
        ],
        outage_coverage: {
          primary_suppliers: 2,
          covered_suppliers: 2,
          full_demand_normal_cap: 0,
          worst_usable_forecast_per_hour: 12,
        },
        accounts: plan.latest.plan.accounts.map((row, i) => ({ ...row, share: i ? 0.125 : 0.875 })),
      },
    }
    snapshot = { ...plan, latest, last_success: latest }
    open()
    await readText('87.5%')
    const risk = wrapper!.get('[aria-label="采购方案冗余"]')
    for (const text of [
      '集中度已放宽',
      '常态上限 35%',
      '本轮上限 87.5%',
      '可承接 48',
      '预测需求 60',
      'N−1',
      '可接管 2 / 2',
      '全负载 0 / 2',
      '最差可承接 12',
    ])
      expect(risk.text()).toContain(text)
    expect(wrapper!.get('.exposure-card').text()).toContain('未开放')
    const shares = wrapper!.get('table[aria-label="预计采购分配"]')
    expect(
      risk.element.compareDocumentPosition(shares.element) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy()
  })

  test('outage-only degradation keeps the ordinary cap and shows zero backup capacity explicitly', async () => {
    const plan = allocation(id)
    const latest = {
      ...plan.latest,
      plan: {
        ...plan.latest.plan,
        continuity_state: 'degraded',
        normal_merchant_cap: 0.35,
        merchant_cap: 0.35,
        requested_forecast_per_hour: 60,
        usable_forecast_per_hour: 60,
        continuity_reasons: ['full_normal_outage_coverage_unavailable'],
        accounts: [
          { ...plan.latest.plan.accounts[0], share: 0.34 },
          { ...plan.latest.plan.accounts[1], share: 0.33 },
          { ...plan.latest.plan.accounts[1], supplier_id: 43, listing_id: 13, share: 0.33 },
        ],
        outage_coverage: {
          primary_suppliers: 3,
          covered_suppliers: 0,
          full_demand_normal_cap: 0,
          worst_usable_forecast_per_hour: 0,
        },
      },
    }
    snapshot = { ...plan, latest }
    open()
    await readText('采购冗余降级')
    const risk = wrapper!.get('[aria-label="采购方案冗余"]')
    expect(risk.text()).not.toContain('集中度已放宽')
    expect(risk.text()).toContain('最差可承接 0')
  })
})
