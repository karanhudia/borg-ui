import React, { useState, useEffect, useRef } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { useLocation } from 'react-router-dom'
import { hasConsentBeenGiven, loadUserPreference, setAnalyticsPlan } from '../utils/analytics'
import AnalyticsConsentDialog from './AnalyticsConsentDialog'
import AnnouncementModal from './AnnouncementModal'
import AppHeader from './AppHeader'
import AppSidebar from './AppSidebar'
import { useAuth } from '../hooks/useAuth'
import { useAnnouncementSurface } from '../hooks/useAnnouncementSurface'
import { useSystemInfo } from '../hooks/useSystemInfo'
import PasskeyEnrollmentPrompt from './PasskeyEnrollmentPrompt'
import UpgradeDialog from './UpgradeDialog'
import { QuickStartProvider } from './quick-start/QuickStartProvider'
import { forgetPendingDeletes } from './jobs/jobCache'
import { useActiveBackendTarget } from '../services/remoteBackends/context'
import {
  clearPasskeyPromptIgnore,
  clearPasskeyPromptSnooze,
  clearRecentPasswordLogin,
  hasRecentPasswordLogin,
  ignorePasskeyPrompt,
  isPasskeyPromptIgnored,
  isPasskeyPromptSnoozed,
  snoozePasskeyPrompt,
} from '../utils/passkeyPrompt'
import { isWebAuthnSupported } from '../utils/webauthn'
import { Box, Container, Toolbar } from '@mui/material'

const drawerWidth = 240
type ActivePostLoginSurface = 'passkey' | 'announcement' | 'analytics' | null

export default function Layout({ children }: { children: React.ReactNode }) {
  const {
    user,
    proxyAuthEnabled,
    refreshUser,
    canEnrollPasskeyFromRecentLogin,
    clearRecentPasskeyEnrollmentState,
  } = useAuth()
  const {
    announcement,
    acknowledgeAnnouncement,
    snoozeAnnouncement,
    trackAnnouncementCtaClick,
    settled: announcementSettled,
  } = useAnnouncementSurface()
  const { data: systemInfo } = useSystemInfo()

  // Segment Umami visitors by plan. Read straight from the query so a loading
  // or failed system-info never reports a paid install as community, and so
  // switching backend target (which clears the cache) drops the old plan.
  useEffect(() => {
    setAnalyticsPlan(systemInfo?.plan ?? null)
  }, [systemInfo?.plan])
  const [mobileOpen, setMobileOpen] = useState(false)
  const [showConsentDialog, setShowConsentDialog] = useState(false)
  const [consentChecked, setConsentChecked] = useState(false)
  const [showPasskeyPrompt, setShowPasskeyPrompt] = useState(false)
  // Set by QuickStartProvider while an empty install decides how to start.
  const [firstStartBusy, setFirstStartBusy] = useState(false)
  const activeBackendTarget = useActiveBackendTarget()
  const queryClient = useQueryClient()
  const { pathname } = useLocation()
  const previousBackendTargetId = useRef(activeBackendTarget.id)

  useEffect(() => {
    const checkConsent = async () => {
      await loadUserPreference()
      if (hasConsentBeenGiven() === false) {
        setShowConsentDialog(true)
      } else {
        setShowConsentDialog(false)
      }
      setConsentChecked(true)
    }
    checkConsent()
  }, [])

  useEffect(() => {
    if (previousBackendTargetId.current === activeBackendTarget.id) {
      return
    }

    previousBackendTargetId.current = activeBackendTarget.id
    forgetPendingDeletes(queryClient)
    queryClient.clear()
  }, [activeBackendTarget.id, queryClient])

  useEffect(() => {
    if (!user?.username) {
      setShowPasskeyPrompt(false)
      return
    }

    const shouldPrompt =
      isWebAuthnSupported() &&
      !proxyAuthEnabled &&
      (user.passkey_count ?? 0) === 0 &&
      hasRecentPasswordLogin() &&
      canEnrollPasskeyFromRecentLogin &&
      !isPasskeyPromptIgnored(user.username) &&
      !isPasskeyPromptSnoozed(user.username)

    setShowPasskeyPrompt(shouldPrompt)
  }, [canEnrollPasskeyFromRecentLogin, proxyAuthEnabled, user?.passkey_count, user?.username])

  const handlePasskeyPromptSnooze = () => {
    if (user?.username) {
      snoozePasskeyPrompt(user.username)
    }
    clearRecentPasswordLogin()
    clearRecentPasskeyEnrollmentState()
    setShowPasskeyPrompt(false)
  }

  const handlePasskeyPromptIgnore = () => {
    if (user?.username) {
      ignorePasskeyPrompt(user.username)
    }
    clearRecentPasswordLogin()
    clearRecentPasskeyEnrollmentState()
    setShowPasskeyPrompt(false)
  }

  const handlePasskeyPromptSuccess = async () => {
    if (user?.username) {
      clearPasskeyPromptIgnore(user.username)
      clearPasskeyPromptSnooze(user.username)
    }
    clearRecentPasswordLogin()
    clearRecentPasskeyEnrollmentState()
    await refreshUser()
    setShowPasskeyPrompt(false)
  }

  // One at a time, and an open one is never swapped for another: nothing shows
  // until the consent answer is known, and that question comes first. After a login
  // this mounts just before the redirect, when a first start is not looked for yet.
  let activeSurface: ActivePostLoginSurface = null
  if (consentChecked && pathname !== '/login') {
    if (showConsentDialog) activeSurface = 'analytics'
    // Not over the first-start choice: a restore may replace this account.
    else if (showPasskeyPrompt) activeSurface = firstStartBusy ? null : 'passkey'
    else if (announcement) activeSurface = 'announcement'
  }

  return (
    <QuickStartProvider
      allowAutoOpen={consentChecked && announcementSettled && activeSurface === null}
      onFirstStartBusy={setFirstStartBusy}
    >
      <Box sx={{ display: 'flex' }}>
        <AppHeader onToggleMobileMenu={() => setMobileOpen(!mobileOpen)} />

        <AppSidebar mobileOpen={mobileOpen} onClose={() => setMobileOpen(false)} />

        <Box
          component="main"
          sx={{
            flexGrow: 1,
            minWidth: 0,
            px: { xs: 1.5, sm: 2.5, md: 3 },
            py: { xs: 2, sm: 3 },
            width: { sm: `calc(100% - ${drawerWidth}px)` },
            minHeight: '100vh',
            backgroundColor: 'background.default',
          }}
        >
          <Toolbar />
          <Container maxWidth="xl" sx={{ mt: { xs: 1, sm: 2 }, px: { xs: 0, sm: 1 } }}>
            {children}
          </Container>
        </Box>

        <AnnouncementModal
          announcement={announcement}
          open={activeSurface === 'announcement'}
          onAcknowledge={acknowledgeAnnouncement}
          onSnooze={snoozeAnnouncement}
          onCtaClick={trackAnnouncementCtaClick}
        />
        <AnalyticsConsentDialog
          open={activeSurface === 'analytics'}
          onClose={() => setShowConsentDialog(false)}
        />
        <PasskeyEnrollmentPrompt
          open={activeSurface === 'passkey'}
          onSnooze={handlePasskeyPromptSnooze}
          onIgnore={handlePasskeyPromptIgnore}
          onSuccess={handlePasskeyPromptSuccess}
        />
        <UpgradeDialog />
      </Box>
    </QuickStartProvider>
  )
}
