import { useEffect, useRef, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import { toast } from 'react-hot-toast'
import { useAuth } from '../../hooks/useAuth'
import { translateBackendKey } from '../../utils/translateBackendKey'
import RecoveryKitDialog from '../../components/recovery-kit/RecoveryKitDialog'
import SelfRestoreWizard from '../../components/self-restore/SelfRestoreWizard'
import { useLastRestoreNotice } from './useLastRestoreNotice'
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
  const { status, estimate, setup, dismissNudge, repoint, adopt } = useThisMachine({ canManage })
  const [kitOpen, setKitOpen] = useState(false)
  const [restoreOpen, setRestoreOpen] = useState(false)
  useLastRestoreNotice(status.data?.last_restore)
  // Opens by itself when the first off-machine copy is added while the
  // dashboard is open; otherwise the card's prompt stays until a kit is saved.
  const off = status.data?.enabled === false
  const kitPrompt = !off && status.data?.kit_prompt
  const lastPrompt = useRef(kitPrompt)
  useEffect(() => {
    if (canManage && lastPrompt.current === false && kitPrompt) setKitOpen(true)
    lastPrompt.current = kitPrompt
  }, [kitPrompt, canManage])
  if (!status.data || off) return null
  const repositoryId = status.data.repository_id
  const toRepositories = (thisMachine: ThisMachineRepositoryIntent) =>
    navigate('/repositories', { state: { thisMachine } })

  return (
    <>
      <ThisMachineCard
        status={status.data}
        canManage={canManage}
        estimate={estimate.data}
        settingUp={setup.isPending}
        repointing={repoint.isPending}
        adopting={adopt.isPending}
        browseHref={(archiveId) =>
          archiveId != null
            ? `/archives/${repositoryId}/${archiveId}`
            : `/archives?repo=${repositoryId}`
        }
        onAddDisk={() => toRepositories({ action: 'add', repositoryLocation: 'local' })}
        onAddServer={() => toRepositories({ action: 'add', repositoryLocation: 'ssh' })}
        onCopyToCloud={() => repositoryId && toRepositories({ action: 'edit', repositoryId })}
        onDismissNudge={() => dismissNudge.mutate(undefined, { onError: showError })}
        onSetUp={() => setup.mutate(undefined, { onError: showError })}
        onRepoint={() => repoint.mutate(undefined, { onError: showError })}
        onAdopt={(repositoryId) => adopt.mutate(repositoryId, { onError: showError })}
        onSaveKit={() => setKitOpen(true)}
        onRestoreSettings={() => setRestoreOpen(true)}
      />
      <RecoveryKitDialog open={kitOpen} onClose={() => setKitOpen(false)} />
      {restoreOpen && <SelfRestoreWizard open thisMachine onClose={() => setRestoreOpen(false)} />}
    </>
  )
}
