import { computed, toValue, type MaybeRefOrGetter } from 'vue'
import { useMutation, useQuery, useQueryClient, type QueryClient } from '@tanstack/vue-query'
import { z } from 'zod'
import { control, modelsSchema, signedIn, type ModelDirectory } from './control'
import { exposureSchema, newestExposure, type Exposure } from './exposure'
import { allocationSchema, type ModelAllocation } from './planSchema'

const userKey = () => signedIn.value?.id ?? null
export const catalogKey = () => ['models', userKey()] as const
export const allocationKey = (model: string) => ['allocation', userKey(), model] as const
function cacheExposure(client: QueryClient, key: ReturnType<typeof allocationKey>, next: Exposure) {
  client.setQueryData<ModelDirectory>(['models', key[1]], (directory) => {
    if (!directory) return directory
    const update = (row: ModelDirectory['models'][number]) =>
      row.model === key[2] ? { ...row, exposure: newestExposure(row.exposure, next) } : row
    return {
      ...directory,
      models: directory.models.map(update),
      archived_models: directory.archived_models.map(update),
    }
  })
}
export function useModelDirectory(auto: MaybeRefOrGetter<boolean> = false) {
  const client = useQueryClient()
  return useQuery({
    queryKey: computed(catalogKey),
    queryFn: async ({ queryKey, signal }) => {
      const data = await control('workspace/models', 'GET', undefined, modelsSchema, signal)
      const prior = client.getQueryData<ModelDirectory>(queryKey)
      if (prior) {
        const versions = new Map(
          [...prior.models, ...prior.archived_models].map((row) => [row.model, row.exposure]),
        )
        for (const row of [...data.models, ...data.archived_models])
          if (row.exposure) row.exposure = newestExposure(versions.get(row.model), row.exposure)
      }
      return data
    },
    enabled: computed(() => !!signedIn.value),
    staleTime: 15_000,
    refetchInterval: () => (toValue(auto) ? 30_000 : false),
  })
}
export function useModelAllocation(model: MaybeRefOrGetter<string>, auto: MaybeRefOrGetter<boolean>) {
  const client = useQueryClient()
  return useQuery({
    queryKey: computed(() => allocationKey(toValue(model))),
    queryFn: async ({ queryKey, signal }) => {
      const id = queryKey[2]
      const record = await control(
        'workspace/models/' + encodeURIComponent(id) + '/allocation',
        'GET',
        undefined,
        allocationSchema,
        signal,
      )
      if (record.model !== id) throw new Error('方案型号与当前工作台不一致。')
      const prior = client.getQueryData<ModelAllocation>(queryKey)
      record.exposure = newestExposure(prior?.exposure, record.exposure)
      cacheExposure(client, queryKey, record.exposure)
      return record
    },
    enabled: computed(() => !!signedIn.value && !!toValue(model)),
    refetchInterval: (query) => {
      const data = query.state.data
      if (data && (['queued', 'running'].includes(data.status) || data.exposure.status === 'pending'))
        return 2000
      return toValue(auto) ? 30_000 : false
    },
  })
}
export function useExposureChange() {
  const client = useQueryClient()
  return useMutation({
    mutationFn: async (change: { model: string; desired: boolean; version: number }) => {
      const key = allocationKey(change.model)
      // The next read must occur after the versioned write.
      await client.cancelQueries({ queryKey: key })
      const { exposure } = await control(
        'workspace/models/' + encodeURIComponent(change.model) + '/exposure',
        'PUT',
        { desired: change.desired, expected_version: change.version },
        z.object({ exposure: exposureSchema }),
      )
      client.setQueryData<ModelAllocation>(
        key,
        (prior) => prior && { ...prior, exposure: newestExposure(prior.exposure, exposure) },
      )
      cacheExposure(client, key, exposure)
    },
    onSettled: (_data, _error, variables) => {
      void client.invalidateQueries({ queryKey: allocationKey(variables.model) })
    },
  })
}
