import type { RepositoryData } from '../../services/api'
import type { Repository } from '../../types'

/** Whether an edit changes what the recovery kit holds for a repository:
 *  its location, passphrase or SSH connection. The edit form resends the
 *  unchanged path and a blank passphrase. */
export function changesKitSecrets(
  repository: Pick<Repository, 'path' | 'connection_id'>,
  data: Pick<RepositoryData, 'path' | 'passphrase' | 'connection_id'>
): boolean {
  if ((data.passphrase ?? '').trim()) return true
  if (data.path !== undefined && data.path.trim() !== repository.path) return true
  return (
    data.connection_id !== undefined &&
    (data.connection_id ?? null) !== (repository.connection_id ?? null)
  )
}
