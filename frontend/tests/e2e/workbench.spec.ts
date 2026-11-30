import { expect, test } from '@playwright/test'
import { allocation, boundAllocation, modelRow, stamp } from '../fixtures/allocation'

for (const [protocol, protocolName] of [
  ['responses', 'OpenAI Responses'],
  ['chat', 'Chat Completions'],
  ['messages', 'Anthropic Messages'],
]) {
  test('registers an exact ' + protocol + ' model and follows its first plan', async ({ page }) => {
    const model = 'Fixture-Mix-' + protocol
    const models: ReturnType<typeof modelRow>[] = []
    const data = allocation(model, protocol)
    Object.assign(data.latest.plan, {
      continuity_state: 'degraded',
      normal_merchant_cap: 0.35,
      merchant_cap: 0.75,
      usable_forecast_per_hour: 48,
      requested_forecast_per_hour: 60,
      continuity_reasons: ['normal_concentration_unattainable', 'full_normal_outage_coverage_unavailable'],
      outage_coverage: {
        primary_suppliers: 2,
        covered_suppliers: 2,
        full_demand_normal_cap: 0,
        worst_usable_forecast_per_hour: 12,
      },
    })
    let reads = 0
    const queued = { ...data, status: 'queued', latest: null, last_success: null, history: [] }
    await page.route('**/api/**', async (route) => {
      const pathname = new URL(route.request().url()).pathname
      const request = route.request()
      const send = (value: unknown, status = 200) => route.fulfill({ status, json: value })
      if (pathname === '/api/session')
        return send({
          user: { id: 7, role: 'operator', username: 'planner', active: true },
          csrf_token: 'example-fixture-token',
        })
      if (pathname === '/api/models') return send({ hours: 24, models: [], as_of: stamp })
      if (pathname === '/api/workspace/merchant-colors')
        return send({ revision: 1, neutral: '#8899aa', vendors: [], merchants: [] })
      if (pathname === '/api/workspace/models/validate') {
        expect(request.postDataJSON()).toEqual({ model, protocol })
        return send({
          verified: true,
          model,
          protocol,
          observed_at: stamp,
          verified_listings: 2,
          vendor: 'other',
        })
      }
      if (pathname === '/api/workspace/models') {
        if (request.method() === 'GET')
          return send({
            revision: models.length + 1,
            models,
            vendors: [{ key: 'other', label: '其他厂商', color: '#8899aa' }],
          })
        expect(request.postDataJSON()).toMatchObject({ model, expected_revision: 1 })
        if (protocol === 'responses') expect(request.postDataJSON()).not.toHaveProperty('protocol')
        else expect(request.postDataJSON().protocol).toBe(protocol)
        expect(request.headers()['x-csrf-token']).toBe('example-fixture-token')
        models.push(modelRow(model, protocol))
        return send({ revision: 2, model: models[0], allocation: queued }, 201)
      }
      if (pathname === '/api/workspace/models/' + model + '/allocation')
        return send(++reads > 1 ? data : queued)
      return send({}, 503)
    })
    await page.goto('/')
    await page.getByRole('link', { name: '添加模型' }).first().click({ timeout: 4500 })
    await page.getByLabel('精确型号').fill(model)
    if (protocol !== 'responses') {
      await page.getByRole('combobox', { name: '协议', exact: true }).click()
      await page.getByRole('option', { name: protocolName, exact: true }).click()
    }
    await page.getByRole('dialog').getByRole('button', { name: '添加模型', exact: true }).click()
    await expect(page).toHaveURL(new RegExp('#model/' + model + '/overview$'))
    await expect(page.getByRole('heading', { name: model, exact: true })).toBeVisible()
    await expect(page.getByRole('table', { name: '预计采购分配' })).toContainText('75%', { timeout: 12000 })
    await expect(page.getByRole('complementary', { name: '采购方案冗余' })).toContainText('本轮上限 75%')
    await expect(page.getByRole('switch', { name: '向 Sub2API 开放' })).not.toBeChecked()
    await page.getByRole('link', { name: '市场分析', exact: true }).click()
    await expect(page.getByRole('heading', { name: '模型市场行情' })).toBeVisible()
    await expect(page.getByText('预计采购 75%', { exact: true }).first()).toBeVisible()
  })
}

test('keeps current and target shares readable at phone and desktop widths while awaiting A6 receipts', async ({
  page,
}) => {
  const model = 'Fixture-Bound-Chat'
  const data = boundAllocation(model, 'chat')
  await page.route('**/api/**', async (route) => {
    const path = new URL(route.request().url()).pathname
    const send = (json: unknown) => route.fulfill({ json })
    if (path === '/api/session')
      return send({
        user: { id: 8, role: 'viewer', username: 'reader', active: true },
        csrf_token: 'fixture-viewer',
      })
    if (path === '/api/workspace/models')
      return send({
        revision: 1,
        models: [{ ...modelRow(model, 'chat'), exposure: data.exposure }],
        vendors: [],
      })
    if (path === '/api/workspace/models/' + model + '/allocation') return send(data)
    if (path === '/api/workspace/merchant-colors')
      return send({
        revision: 1,
        neutral: '#8899aa',
        vendors: [],
        merchants: [{ supplier_id: 17, color: '#876543', selected: true }],
      })
    if (path === '/api/models') return send({ hours: 24, models: [], as_of: stamp })
    return route.fulfill({ status: 404, json: {} })
  })
  await page.goto('/#model/' + model + '/overview')
  const section = page.getByRole('region', { name: '当前派单与全市场目标' })
  await expect(section).toContainText('现有商户继续派单')
  await expect(page.getByRole('switch', { name: '向 Sub2API 开放' })).toBeDisabled()
  const candidate = section.getByRole('row').filter({ has: page.getByRole('rowheader', { name: /挂牌 31/ }) })
  await expect(candidate).toContainText('等待准备回执')
  for (const width of [320, 390, 1280]) {
    await page.setViewportSize({ width, height: 860 })
    await expect(candidate.getByRole('cell', { name: '0%', exact: true })).toBeVisible()
    await expect(candidate.getByRole('cell', { name: '45%', exact: true })).toBeVisible()
    expect(
      await section.evaluate((el) => ({
        pageFits: document.documentElement.scrollWidth <= window.innerWidth,
        tableFits:
          el.scrollWidth <= el.clientWidth &&
          el.querySelector('table')!.getBoundingClientRect().right <= window.innerWidth,
      })),
      'width ' + width,
    ).toEqual({ pageFits: true, tableFits: true })
  }
})
