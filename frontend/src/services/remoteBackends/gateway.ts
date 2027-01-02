import { BASE_PATH } from '@/utils/basePath'
import { getBackendTargetAccessHeaderValues } from '../authHeaders'
import { getActiveBackendTarget } from './storage'
import type { BackendTarget } from './types'

type ApiParamValue = string | number | boolean | null | undefined

export const API_BASE_URL = import.meta.env.VITE_API_URL || `${BASE_PATH}/api`

export function getApiBaseUrl(target: BackendTarget = getActiveBackendTarget()): string {
  if (target.kind === 'remote') {
    return `${API_BASE_URL}/remote-clients/${encodeURIComponent(target.id)}/proxy/api`
  }
  return target.apiBaseUrl
}

export function buildApiUrl(
  path: string,
  params: Record<string, ApiParamValue> = {},
  target: BackendTarget = getActiveBackendTarget()
): string {
  const searchParams = new URLSearchParams()

  Object.entries(params).forEach(([key, value]) => {
    if (value !== null && value !== undefined) {
      searchParams.set(key, String(value))
    }
  })

  const query = searchParams.toString()
  const apiBaseUrl = getApiBaseUrl(target)
  return query ? `${apiBaseUrl}${path}?${query}` : `${apiBaseUrl}${path}`
}

// A request that hangs must not keep live updates from being tried again.
const URL_TOKEN_TIMEOUT_MS = 15_000

/**
 * The `token` parameter of a URL the browser opens without headers (the event
 * stream, downloads): a short-lived URL token from the server. The access
 * token never goes into a URL. For a remote target the server puts that
 * target's authorization, taken from the request header, into the URL token.
 */
export async function fetchUrlTokenParams(
  target: BackendTarget = getActiveBackendTarget()
): Promise<{ token?: string }> {
  const headers = getBackendTargetAccessHeaderValues(target.id)
  if (!headers) return {}

  const localApiBaseUrl = target.kind === 'remote' ? API_BASE_URL : target.apiBaseUrl
  const response = await fetch(`${localApiBaseUrl}/auth/url-token`, {
    method: 'POST',
    headers: { ...headers, 'Content-Type': 'application/json' },
    body: JSON.stringify(target.kind === 'remote' ? { remote_client_id: target.id } : {}),
    signal: AbortSignal.timeout(URL_TOKEN_TIMEOUT_MS),
  })
  if (!response.ok) {
    throw new Error(`URL token request failed with status ${response.status}`)
  }
  const body: { token: string } = await response.json()
  return { token: body.token }
}

export async function buildDownloadUrl(
  path: string,
  params: Record<string, ApiParamValue> = {}
): Promise<string> {
  const target = getActiveBackendTarget()
  return buildApiUrl(path, { ...params, ...(await fetchUrlTokenParams(target)) }, target)
}
