import type { SourceLocation } from '../types'

function remoteConnectionId(location: SourceLocation): number | null {
  return location.source_type === 'remote' && location.source_ssh_connection_id != null
    ? Number(location.source_ssh_connection_id)
    : null
}

/** The host the plan's first database, else container, source runs its
 * scripts on, or null. */
function inheritedScriptConnectionId(locations: SourceLocation[]): number | null {
  for (const kind of ['database', 'container'] as const) {
    const location = locations.find((item) => item[kind])
    const id = location ? remoteConnectionId(location) : null
    if (location?.[kind]?.script_execution_target === 'source' && id !== null) return id
  }
  return null
}

/** The host a plan script set to "source" runs on: the one SSH connection every
 * remote location shares, else the host its database or container source runs
 * scripts on, else null. Mirrors the backend's plan_script_host_id. */
export function planSourceHostConnectionId(
  locations: SourceLocation[] | null | undefined
): number | null {
  const list = locations || []
  const ids = new Set(list.map(remoteConnectionId).filter((id): id is number => id !== null))
  if (ids.size === 1) return [...ids][0]
  return inheritedScriptConnectionId(list)
}
