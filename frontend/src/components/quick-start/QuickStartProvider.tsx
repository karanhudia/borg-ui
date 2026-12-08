import { useCallback, useEffect, useMemo, useState, type ReactNode } from 'react'

import { useAuth } from '../../hooks/useAuth'
import QuickStartDialog, { type QuickStartTrigger } from './QuickStartDialog'
import { QuickStartContext } from './quickStartContext'
import { useQuickStartAutoOpen } from './useQuickStartAutoOpen'
import { WelcomeFlow } from '../welcome/WelcomeFlow'

interface QuickStartProviderProps {
  children: ReactNode
  /** False while another first-login surface (consent, passkey, announcement) is up. */
  allowAutoOpen: boolean
  /** True while an empty install's first start is undecided or open, so
   *  optional prompts (passkey enrolment) wait until after it. */
  onFirstStartBusy?: (busy: boolean) => void
}

export function QuickStartProvider({
  children,
  allowAutoOpen,
  onFirstStartBusy,
}: QuickStartProviderProps) {
  const { hasGlobalPermission } = useAuth()
  // Quick Start creates a repository; the Repositories page gates that on the same permission.
  const canQuickStart = hasGlobalPermission('repositories.manage_all')
  // How it was opened, for analytics; null while closed.
  const [openedBy, setOpenedBy] = useState<QuickStartTrigger | null>(null)
  const openQuickStart = useCallback(() => setOpenedBy('manual'), [])
  // An empty install first asks: protect this machine, or restore a Borg UI?
  // Setting up This machine is an admin's call; others go to Quick Start.
  const canWelcome = hasGlobalPermission('settings.system.manage')
  const [welcomeOpen, setWelcomeOpen] = useState(false)
  const autoOpen = useCallback(
    () => (canWelcome ? setWelcomeOpen(true) : setOpenedBy('auto')),
    [canWelcome]
  )

  const { pending } = useQuickStartAutoOpen({
    enabled: canQuickStart && allowAutoOpen && openedBy === null && !welcomeOpen,
    eligible: canQuickStart && openedBy === null && !welcomeOpen,
    onOpen: autoOpen,
  })
  const busy = pending || welcomeOpen || (openedBy !== null && openedBy !== 'manual')
  useEffect(() => onFirstStartBusy?.(busy), [busy, onFirstStartBusy])

  const value = useMemo(
    () => (canQuickStart ? { openQuickStart } : null),
    [canQuickStart, openQuickStart]
  )

  return (
    <QuickStartContext.Provider value={value}>
      {children}
      {canQuickStart && canWelcome && (
        <WelcomeFlow
          open={welcomeOpen}
          onClose={() => setWelcomeOpen(false)}
          onQuickStart={() => setOpenedBy('welcome')}
        />
      )}
      {canQuickStart && (
        <QuickStartDialog
          open={openedBy !== null}
          // Only read while open.
          trigger={openedBy ?? 'manual'}
          onClose={() => setOpenedBy(null)}
          canAddMachine={hasGlobalPermission('settings.ssh.manage')}
        />
      )}
    </QuickStartContext.Provider>
  )
}
