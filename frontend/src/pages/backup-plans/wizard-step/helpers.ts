import type { SSHConnection } from '../types'

export function getPathBasename(path: string): string {
  if (!path) return path
  const trimmed = path.replace(/\/+$/, '')
  const lastSlash = trimmed.lastIndexOf('/')
  if (lastSlash < 0) return trimmed
  const basename = trimmed.slice(lastSlash + 1)
  return basename || trimmed
}

/** The friendly name set on the remote machine, with its address, or just the
 * address when it has none. */
export function formatSshConnectionLabel(connection: SSHConnection): string {
  const address = `${connection.username}@${connection.host}:${connection.port}`
  const name = connection.mount_point?.trim()
  return name && name !== connection.host ? `${name} (${address})` : address
}
