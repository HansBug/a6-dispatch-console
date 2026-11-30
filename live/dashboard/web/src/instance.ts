/** Public installation settings returned with an authenticated session. */
export interface WorkspaceSettings {
  active_model: string
  group_id: number
  api_origin: string | null
  market_origin: string | null
  native_origin: string | null
}

export const workspace: WorkspaceSettings = {
  active_model: 'example-model',
  group_id: 1,
  api_origin: null,
  market_origin: null,
  native_origin: null,
}
