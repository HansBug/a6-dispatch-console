/** Public installation settings returned with an authenticated session. */
export interface WorkspaceSettings {
  active_model?: string | null
  group_id?: number | null
  api_origin: string | null
  market_origin: string | null
  native_origin: string | null
}

export const workspace: WorkspaceSettings = {
  api_origin: null,
  market_origin: null,
  native_origin: null,
}
