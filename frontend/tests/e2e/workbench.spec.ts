import { expect, test } from '@playwright/test'
import { allocation, modelRow, stamp } from '../fixtures/allocation'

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
