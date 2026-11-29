import { useNavigate } from 'react-router-dom'
import { toast } from 'react-hot-toast'
import { useAuth } from '../../hooks/useAuth'
import { translateBackendKey } from '../../utils/translateBackendKey'
import { ThisMachineCard } from './ThisMachineCard'
import { useThisMachine } from './useThisMachine'

/** Where the nudge sends people; read by the Repositories page. */
export type ThisMachineRepositoryIntent =
  { action: 'add'; repositoryLocation: 'local' | 'ssh' } | { action: 'edit'; repositoryId: number }

// eslint-disable-next-line @typescript-eslint/no-explicit-any
const showError = (error: any) => {
  const message = translateBackendKey(error?.response?.data?.detail)
  if (message) toast.error(message)
}

export function ThisMachinePanel() {
  const navigate = useNavigate()
  const { hasGlobalPermission } = useAuth()
  const canManage = hasGlobalPermission('settings.system.manage')
  const { status, estimate, setup, dismissNudge, repoint } = useThisMachine({ canManage })
  if (!status.data) return null
  const repositoryId = status.data.repository_id
  const toRepositories = (thisMachine: ThisMachineRepositoryIntent) =>
    navigate('/repositories', { state: { thisMachine } })

  return (
    <ThisMachineCard
      status={status.data}
      canManage={canManage}
      estimate={estimate.data}
      settingUp={setup.isPending}
      repointing={repoint.isPending}
      onBrowse={(archiveId) =>
        navigate(
          archiveId != null
            ? `/archives/${repositoryId}/${archiveId}`
            : `/archives?repo=${repositoryId}`
        )
      }
      onAddDisk={() => toRepositories({ action: 'add', repositoryLocation: 'local' })}
      onAddServer={() => toRepositories({ action: 'add', repositoryLocation: 'ssh' })}
      onCopyToCloud={() => repositoryId && toRepositories({ action: 'edit', repositoryId })}
      onDismissNudge={() => dismissNudge.mutate(undefined, { onError: showError })}
      onSetUp={() => setup.mutate(undefined, { onError: showError })}
      onRepoint={() => repoint.mutate(undefined, { onError: showError })}
    />
  )
}
