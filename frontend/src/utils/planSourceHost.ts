import type { SourceLocation } from '../types'

/** The one SSH connection every remote location shares, or null when the plan
 * has no remote location or spans several hosts. Mirrors the backend rule for
 * running a plan script on the source host. */
export function planSourceHostConnectionId(
  locations: SourceLocation[] | null | undefined
): number | null {
  const ids = new Set(
    (locations || [])
      .filter(
        (location) => location.source_type === 'remote' && location.source_ssh_connection_id != null
      )
      .map((location) => Number(location.source_ssh_connection_id))
  )
  return ids.size === 1 ? [...ids][0] : null
}
