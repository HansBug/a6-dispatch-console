import { workspace } from './instance.ts'

export type Section =
  | 'portfolio'
  | 'ledger'
  | 'infrastructure'
  | 'pressure'
  | 'settings'
  | 'users'
  | 'guide'
  | 'account'
export type ModelTab = 'overview' | 'market' | 'procurement' | 'usage' | 'native'
export type Route =
  | { section: Section; model: null; tab: 'overview' }
  | { section: 'model'; model: string; tab: ModelTab }
export const modelTabs: { id: ModelTab; name: string }[] = [
  { id: 'overview', name: '模型概览' },
  { id: 'market', name: '市场分析' },
  { id: 'procurement', name: '采购演算' },
  { id: 'usage', name: '用量与结算' },
  { id: 'native', name: '原生配置' },
]
const sections: Section[] = [
  'portfolio',
  'ledger',
  'infrastructure',
  'pressure',
  'settings',
  'users',
  'guide',
  'account',
]
export const modelHref = (model: string, tab: ModelTab = 'overview') =>
  '#model/' + encodeURIComponent(model) + '/' + tab
export function parseRoute(hash: string): Route {
  const value = hash.replace(/^#\/?/, '')
  const parts = value.split('/')
  if (parts[0] === 'model' && parts[1]) {
    let model = ''
    try {
      model = decodeURIComponent(parts[1])
    } catch {}
    if (/^[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,119}$/.test(model)) {
      const tab = modelTabs.find((t) => t.id === parts[2])?.id ?? 'overview'
      return { section: 'model', model, tab }
    }
  }
  if (sections.includes(value as Section)) return { section: value as Section, model: null, tab: 'overview' }
  const aliases: Record<string, ModelTab> = {
    overview: 'overview',
    market: 'market',
    procurement: 'procurement',
    strategy: 'procurement',
    usage: 'usage',
    requests: 'usage',
    native: 'native',
  }
  if (Object.hasOwn(aliases, value)) return { section: 'model', model: workspace.active_model, tab: aliases[value] }
  return { section: 'portfolio', model: null, tab: 'overview' }
}
