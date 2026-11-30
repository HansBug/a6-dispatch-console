import assert from 'node:assert/strict'
import { test } from 'vitest'
import { modelHref, parseRoute } from '../src/navigation.ts'

test('common views and legacy links resolve independently of the model registry', () => {
  assert.deepEqual(parseRoute(''), {section:'portfolio', model:null, tab:'overview'})
  assert.equal(parseRoute('#ledger').section, 'ledger')
  assert.equal(parseRoute('#strategy').section, 'portfolio')
  assert.equal(parseRoute('#models/new').section, 'add-model')
})

test('exact model links retain their pool and tab while malformed links fall back safely', () => {
  for (const model of ['example-model','Sample-Mixed-Chat','LongCat-2.0']) {
    assert.deepEqual(parseRoute(modelHref(model,'market')), {section:'model', model, tab:'market'})
  }
  for (const value of ['#model/%E0%A4/overview', '#model/a%2Fb/market', '#model/a%20b/native']) {
    assert.equal(parseRoute(value).section, 'portfolio')
  }
})
