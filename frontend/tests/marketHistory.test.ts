import assert from 'node:assert/strict'
import { test } from 'vitest'
import { historicSeries, historicValue, historyPoints, vendorModelUrl } from '../src/marketHistory.ts'

test('retained snapshots only contribute one observation and failed acquisitions create a break',()=>{
  const first=1704067200, second=first+600
  const row=(asof:number,status:string,seen:number)=>({market_asof:asof,market_status:status,ts:new Date(seen*1000).toISOString(),summary:{min_input_usd_per_m:.25}})
  const data=[row(first,'fresh',first),row(first,'fresh',first+30),row(first,'stale',first+200),row(second,'fresh',second)]
  const pts=historyPoints(data)
  assert.equal(pts.length,2)
  assert.deepEqual(historicSeries(data,pts,'min_input_usd_per_m',300).map(p=>p[1]),[.25,null,.25])
  assert.equal(historicValue({summary:{median_ttft_ms:0}},'median_ttft_ms'),null)
  assert.equal(historicValue({summary:{median_cache_index:0}},'median_cache_index'),0)
})

test('vendor model documentation links require an official HTTPS host',()=>{
  const trusted='https://platform.claude.com/docs/en/models/sample-model/overview'
  assert.equal(vendorModelUrl(trusted),trusted)
  for(const invalid of ['https://platform.claude.com.example/a','http://developers.openai.com/docs','https://x@y.test/a'])assert.equal(vendorModelUrl(invalid),null)
})
