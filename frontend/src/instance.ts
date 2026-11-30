/** Public installation settings returned with an authenticated session. */
export interface WorkspaceSettings {
  api_origin: string | null
  market_origin: string | null
  native_origin: string | null
}

export const workspace: WorkspaceSettings = {
  api_origin: null,
  market_origin: null,
  native_origin: null,
}
