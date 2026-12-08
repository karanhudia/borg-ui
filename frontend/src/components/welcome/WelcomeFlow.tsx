import { useEffect, useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { backupPlansAPI, thisMachineAPI } from '../../services/api'
import { useWizardFunnel } from '../../hooks/useWizardFunnel'
import { EventAction, EventCategory, failureProps, trackEvent } from '../../utils/analytics'
import { translateBackendKey } from '../../utils/translateBackendKey'
import SelfRestoreWizard from '../self-restore/SelfRestoreWizard'
import type { ThisMachineEstimate } from '../../pages/dashboard-v3/useThisMachine'
import { WelcomeDialog } from './WelcomeDialog'

const RUN_ALREADY_ACTIVE = 'backend.errors.backupPlans.runAlreadyActive'

/**
 * Start fresh: set up This machine, take the first snapshot, then say it is done
 * and offer Quick Start for anything else. Restore: the Borg UI restore wizard.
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
  const [done, setDone] = useState<'started' | 'notStarted' | undefined>()
  const [error, setError] = useState<string | null>(null)
  const estimate = useQuery<ThisMachineEstimate>({
    queryKey: ['this-machine', 'estimate'],
    queryFn: () => thisMachineAPI.estimate().then((r) => r.data),
    enabled: open,
    staleTime: 5 * 60_000,
  })
  // Picking Restore hands over to the restore wizard's own funnel.
  const funnel = useWizardFunnel({
    category: EventCategory.WIZARD,
    open: open && !restoring,
    step: done ? 'done' : 'choose',
    props: { wizard: 'welcome' },
  })

  useEffect(() => {
    if (open) return
    setRestoring(false)
    setDone(undefined)
    setError(null)
  }, [open])

  const startFresh = async () => {
    setStarting(true)
    setError(null)
    let planId: number
    try {
      planId = (await thisMachineAPI.setup()).data.plan_id
    } catch (caught) {
      trackEvent(EventCategory.THIS_MACHINE, EventAction.FAIL, {
        operation: 'setup',
        surface: 'welcome',
        ...failureProps(caught),
      })
      // eslint-disable-next-line @typescript-eslint/no-explicit-any
      setError(translateBackendKey((caught as any)?.response?.data?.detail))
      setStarting(false)
      return
    }
    // It is set up either way: a first snapshot that cannot start now runs on schedule.
    let started = true
    try {
      await backupPlansAPI.run(planId)
    } catch (caught) {
      // A run already under way (the schedule got there first) is a started snapshot.
      // eslint-disable-next-line @typescript-eslint/no-explicit-any
      started = (caught as any)?.response?.data?.detail?.key === RUN_ALREADY_ACTIVE
    }
    trackEvent(EventCategory.THIS_MACHINE, EventAction.COMPLETE, {
      operation: 'setup',
      surface: 'welcome',
      first_run: started ? 'started' : 'not_started',
    })
    queryClient.invalidateQueries({ queryKey: ['this-machine'] })
    setDone(started ? 'started' : 'notStarted')
    setStarting(false)
  }

  return (
    <>
      <WelcomeDialog
        open={open && !restoring}
        estimate={estimate.data}
        estimateLoading={estimate.isLoading}
        starting={starting}
        done={done}
        error={error}
        onStartFresh={() => void startFresh()}
        onRestore={() => setRestoring(true)}
        onClose={() => {
          // Closing the done step is the finish, not an abandon.
          if (!done) funnel.cancel()
          onClose()
        }}
        onQuickStart={() => {
          onClose()
          onQuickStart()
        }}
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
