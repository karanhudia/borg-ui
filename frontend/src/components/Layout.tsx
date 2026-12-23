import React, { useState, useEffect, useRef } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import {
  hasConsentBeenGiven,
  loadUserPreference,
  onBackendTargetChange,
  onConsentSaved,
  setAnalyticsPlan,
} from '../utils/analytics'
import AnalyticsConsentBanner from './AnalyticsConsentBanner'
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
  const [showConsentBanner, setShowConsentBanner] = useState(false)
  const [consentChecked, setConsentChecked] = useState(false)
  const [showPasskeyPrompt, setShowPasskeyPrompt] = useState(false)
  // Set by QuickStartProvider while an empty install decides how to start.
  const [firstStartBusy, setFirstStartBusy] = useState(false)
  const activeBackendTarget = useActiveBackendTarget()
  const queryClient = useQueryClient()
  const previousBackendTargetId = useRef(activeBackendTarget.id)

  // Set once an answer is saved, so the first check cannot reopen the banner.
  const consentSaved = useRef(false)

  useEffect(() => {
    const checkConsent = async () => {
      await loadUserPreference()
      if (!consentSaved.current && hasConsentBeenGiven() === false) {
        setShowConsentBanner(true)
      } else {
        setShowConsentBanner(false)
      }
      setConsentChecked(true)
    }
    checkConsent()
  }, [])

  // An answer saved anywhere (the banner or Settings) closes the banner.
  useEffect(
    () =>
      onConsentSaved(() => {
        consentSaved.current = true
        setShowConsentBanner(false)
      }),
    []
  )

  useEffect(() => {
    if (previousBackendTargetId.current === activeBackendTarget.id) {
      return
    }

    previousBackendTargetId.current = activeBackendTarget.id
    onBackendTargetChange()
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

  const activeSurface: ActivePostLoginSurface =
    // Not over the first-start choice: a restore may replace this account.
    showPasskeyPrompt && !firstStartBusy
      ? 'passkey'
      : showConsentBanner
        ? 'analytics'
        : announcement
          ? 'announcement'
          : null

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
        {activeSurface === 'analytics' && (
          <AnalyticsConsentBanner onConsentGiven={() => setShowConsentBanner(false)} />
        )}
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
