import { useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { backupPlansAPI, thisMachineAPI } from '../../services/api'
import { translateBackendKey } from '../../utils/translateBackendKey'
import SelfRestoreWizard from '../self-restore/SelfRestoreWizard'
import type { ThisMachineEstimate } from '../../pages/dashboard-v3/useThisMachine'
import { WelcomeDialog } from './WelcomeDialog'

/**
 * Start fresh: set up This machine, take the first snapshot, then Quick Start.
 * Restore: the Borg UI restore wizard.
 */
export function WelcomeFlow({
  open,
  onClose,
  onQuickStart,
}: {
  open: boolean
  onClose: () => void
  onQuickStart: () => void
}) {
  const queryClient = useQueryClient()
  const [restoring, setRestoring] = useState(false)
  const [starting, setStarting] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const estimate = useQuery<ThisMachineEstimate>({
    queryKey: ['this-machine', 'estimate'],
    queryFn: () => thisMachineAPI.estimate().then((r) => r.data),
    enabled: open,
    staleTime: 5 * 60_000,
  })

  const startFresh = async () => {
    setStarting(true)
    setError(null)
    try {
      const { data } = await thisMachineAPI.setup()
      await backupPlansAPI.run(data.plan_id)
      queryClient.invalidateQueries({ queryKey: ['this-machine'] })
      onClose()
      onQuickStart()
      // eslint-disable-next-line @typescript-eslint/no-explicit-any
    } catch (caught: any) {
      setError(translateBackendKey(caught?.response?.data?.detail))
    } finally {
      setStarting(false)
    }
  }

  return (
    <>
      <WelcomeDialog
        open={open && !restoring}
        estimate={estimate.data}
        estimateLoading={estimate.isLoading}
        starting={starting}
        error={error}
        onStartFresh={() => void startFresh()}
        onRestore={() => setRestoring(true)}
        onClose={onClose}
      />
      <SelfRestoreWizard
        open={open && restoring}
        onClose={() => {
          setRestoring(false)
          onClose()
        }}
      />
    </>
  )
}
