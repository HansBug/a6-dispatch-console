import assert from 'node:assert/strict'
import { test } from 'vitest'
import { configureMerchantColors, sellerColor, sellerSelected, vendorColor } from '../src/merchantVisuals.ts'

test('directory is authoritative across models, reordered updates, standby and global deselection', () => {
  const members = Array.from({ length: 32 }, (_, i) => ({
    supplier_id: i + 1,
    color: i === 0 ? '#d17938' : '#366080',
    selected: i !== 1,
  }))
  const dir = {
    version: 1,
    revision: 9,
    neutral: '#8391a7',
    vendors: [{ key: 'openai', label: 'OpenAI', color: '#368a8a' }],
    merchants: members,
  }
  assert.equal(configureMerchantColors(dir), true)
  assert.equal(sellerColor(1), '#d17938')
  assert.equal(sellerColor(2), dir.neutral)
  assert.equal(sellerColor(88), dir.neutral)
  assert.equal(vendorColor('openai'), '#368a8a')
  assert.equal(sellerSelected(1), true)
  const saved = members.map((m) => sellerColor(m.supplier_id))
  assert.equal(configureMerchantColors({ ...dir, revision: 10, merchants: [...members].reverse() }), true)
  assert.deepEqual(
    saved,
    members.map((m) => sellerColor(m.supplier_id)),
  )
  assert.equal(configureMerchantColors({ ...dir, revision: 8, merchants: [] }), false)
  assert.equal(sellerSelected(1), true)
  assert.equal(
    configureMerchantColors({ ...dir, revision: 11, merchants: [{ ...members[0], selected: false }] }),
    true,
  )
  assert.equal(sellerColor(1), dir.neutral)
  assert.equal(configureMerchantColors({ ...dir, revision: 12, neutral: 'url(invalid)' }), false)
})
