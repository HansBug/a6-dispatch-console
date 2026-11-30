import { readonly, shallowRef } from 'vue'

type Directory = {
  revision: number
  neutral: string
  merchants: ReadonlyMap<number, { color: string; selected: boolean }>
  vendors: ReadonlyMap<string, string>
}
const directory = shallowRef<Directory>({
  revision: -1,
  neutral: '#8290a5',
  merchants: new Map(),
  vendors: new Map(),
})
export const merchantColorState = readonly(directory)
const record = (value: unknown): Record<string, unknown> =>
  value !== null && typeof value === 'object' && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : {}
const color = (v: unknown): v is string => typeof v === 'string' && /^#[0-9a-f]{6}$/i.test(v)
const id = (v: unknown): number | null =>
  typeof v === 'number' && Number.isSafeInteger(v) && v > 0 ? v : null
/** A delayed poll must not reinstate an older color or selection after an operator edit. */
export function configureMerchantColors(value: unknown): boolean {
  const input = record(value)
  if (
    (input.version != null && input.version !== 1) ||
    typeof input.revision !== 'number' ||
    !Number.isSafeInteger(input.revision) ||
    input.revision < 0 ||
    input.revision < directory.value.revision ||
    !color(input.neutral) ||
    !Array.isArray(input.merchants) ||
    !Array.isArray(input.vendors)
  )
    return false
  const merchants = new Map<number, { color: string; selected: boolean }>(),
    vendors = new Map<string, string>()
  for (const candidate of input.merchants) {
    const row = record(candidate),
      sid = id(row.supplier_id)
    if (!sid || !color(row.color) || typeof row.selected !== 'boolean' || merchants.has(sid)) return false
    merchants.set(sid, { color: row.color, selected: row.selected })
  }
  for (const candidate of input.vendors) {
    const row = record(candidate)
    if (typeof row.key !== 'string' || !row.key || !color(row.color) || vendors.has(row.key)) return false
    vendors.set(row.key, row.color)
  }
  const previous = directory.value
  if (
    input.revision === previous.revision &&
    input.neutral === previous.neutral &&
    merchants.size === previous.merchants.size &&
    vendors.size === previous.vendors.size &&
    [...merchants].every(([k, v]) => {
      const prior = previous.merchants.get(k)
      return prior?.color === v.color && prior.selected === v.selected
    }) &&
    [...vendors].every(([k, v]) => previous.vendors.get(k) === v)
  )
    return true
  directory.value = { revision: input.revision, neutral: input.neutral, merchants, vendors }
  return true
}
export const neutralColor = () => directory.value.neutral
export const sellerSelected = (sid: unknown) => directory.value.merchants.get(id(sid) ?? 0)?.selected === true
export function sellerColor(sid: unknown): string {
  const row = directory.value.merchants.get(id(sid) ?? 0)
  return row?.selected ? row.color : neutralColor()
}
export const vendorColor = (key: unknown) =>
  typeof key === 'string' ? (directory.value.vendors.get(key) ?? neutralColor()) : neutralColor()
