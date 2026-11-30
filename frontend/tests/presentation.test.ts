import { workspace } from '../src/instance.ts'
import assert from 'node:assert/strict'
import { test } from 'vitest'
import { officialUrl, allocationScenarios, weightAt, numberText, pressureMode } from '../src/presentation.ts'

test('no verified native allocation does not inherit historical percentages', () => {
  const recent = { ts: '2024-01-01T00:00:00Z', revision: 'abc', weights: { '41': 100 }, failovers: { '41': { '52': 100 } } }
  const data = { state: 'native_mismatch', weights: { '41': 0 }, effective_weights: null, last_feasible: recent }
  const scenarios = allocationScenarios(data)
  assert.equal(weightAt(scenarios[0].weights, 41), null)
  assert.equal(weightAt(scenarios[1].weights, 41), 0)
  assert.equal(weightAt(scenarios.find(s => s.id === 'last')!.weights, 41), 100)
  assert.equal(weightAt(scenarios.find(s => s.id === 'last-41')!.weights, 41), 0)
})

test('official merchant links reject credentialed and lookalike URLs', () => {
  workspace.market_origin = 'https://market.example.test'
  assert.equal(officialUrl('https://market.example.test/#/marketplace/supplier/41'),'https://market.example.test/#/marketplace/supplier/41')
  for (const link of ['javascript:alert(1)', 'https://market.example.test.evil.tld', 'https://user@market.example.test/', 'http://market.example.test/']) {
    assert.equal(officialUrl(link), null)
  }
})

test('unknown evidence stays distinct from an observed zero', () => {
  assert.equal(numberText(null), '—')
  assert.equal(numberText(false), '—')
  assert.equal(numberText(0), '0')
  assert.equal(weightAt(null, 71), null)
  assert.equal(weightAt({ '14':100 }, 71), 0)
})

test('historical routing fixture and direct canonical fixture never share an evidence label', () => {
  assert.equal(pressureMode('isolated_native_direct'), 'direct')
  assert.equal(pressureMode('isolated_native_synthetic'), 'historical')
  assert.equal(pressureMode('unrecognized'), 'unknown')
})
