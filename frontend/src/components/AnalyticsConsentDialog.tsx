import { useRef, useState } from 'react'
import { Trans, useTranslation } from 'react-i18next'
import { Box, Button, DialogContent, DialogTitle, Stack, Typography } from '@mui/material'
import { BarChart3, ChevronRight } from 'lucide-react'
import ResponsiveDialog from './shared/ResponsiveDialog'
import { settingsAPI } from '../services/api'
import { resetOptOutCache, trackConsentResponse } from '../utils/analytics'

const SLOW_SAVE_MS = 10_000

interface AnalyticsConsentDialogProps {
  open: boolean
  onClose: () => void
}

/**
 * Asks once for an answer before the app is used. Both answers close it and the app
 * works the same either way, so it has no other way out unless saving fails or stalls.
 */
export default function AnalyticsConsentDialog({ open, onClose }: AnalyticsConsentDialogProps) {
  const { t } = useTranslation()
  // Nothing is pre-set: the answer only exists once one of the buttons is pressed.
  const [saving, setSaving] = useState<boolean | null>(null)
  const [saveFailed, setSaveFailed] = useState(false)
  // A stalled save may still land, so it only adds a way out: the answers stay locked.
  const [saveSlow, setSaveSlow] = useState(false)
  // A retry after a failed save must not count the same answer twice.
  const tracked = useRef<boolean | null>(null)

  const answer = async (analyticsEnabled: boolean) => {
    setSaving(analyticsEnabled)
    setSaveFailed(false)
    // Track the answer BEFORE saving: a decline turns tracking off at once.
    if (tracked.current !== analyticsEnabled) {
      trackConsentResponse(analyticsEnabled)
      tracked.current = analyticsEnabled
    }
    const slowTimer = setTimeout(() => setSaveSlow(true), SLOW_SAVE_MS)
    try {
      await settingsAPI.updatePreferences({
        analytics_enabled: analyticsEnabled,
        analytics_consent_given: true,
        // An Allow that lands late must not replace a No given since in Settings.
        only_if_unanswered: analyticsEnabled,
      })
    } catch (error) {
      console.error('Failed to save analytics preference:', error)
      setSaveFailed(true)
      setSaving(null)
      return
    } finally {
      clearTimeout(slowTimer)
      setSaveSlow(false)
    }
    // Not awaited: the answer is saved, so a slow reload must not keep the dialog up.
    // Usage events stay off until it confirms the answer.
    void resetOptOutCache()
    setSaving(null)
    onClose()
  }

  return (
    <ResponsiveDialog
      open={open}
      maxWidth="sm"
      fullWidth
      footer={
        <Box sx={{ px: 3, pt: { xs: 2, md: 0 }, pb: { xs: 2, md: 3 } }}>
          {saveFailed && (
            <Typography variant="body2" role="alert" sx={{ color: 'error.main', mb: 1.5 }}>
              {t('analyticsConsent.saveFailed')}
            </Typography>
          )}
          <Stack
            direction={{ xs: 'column-reverse', sm: 'row' }}
            spacing={1.5}
            sx={{ justifyContent: 'flex-end' }}
          >
            {/* A failed or stalled save must never lock anyone out of the app. */}
            {(saveFailed || saveSlow) && (
              <Button onClick={onClose} sx={{ mr: { sm: 'auto' } }}>
                {t('analyticsConsent.askLater')}
              </Button>
            )}
            <Button
              variant="outlined"
              onClick={() => answer(false)}
              disabled={saving !== null}
              sx={{ minWidth: 160 }}
            >
              {saving === false ? t('analyticsConsent.saving') : t('analyticsConsent.decline')}
            </Button>
            <Button
              variant="contained"
              onClick={() => answer(true)}
              disabled={saving !== null}
              sx={{ minWidth: 160 }}
            >
              {saving === true ? t('analyticsConsent.saving') : t('analyticsConsent.accept')}
            </Button>
          </Stack>
        </Box>
      }
    >
      <DialogTitle sx={{ display: 'flex', alignItems: 'center', gap: 1.5, fontWeight: 600 }}>
        <BarChart3 size={24} aria-hidden />
        {t('analyticsConsent.title')}
      </DialogTitle>
      <DialogContent>
        <Stack spacing={2}>
          <Box>
            <Typography variant="subtitle2">{t('analyticsConsent.usageTitle')}</Typography>
            <Typography variant="body2" sx={{ color: 'text.secondary' }}>
              {t('analyticsConsent.usageBody')}
            </Typography>
          </Box>
          <Box>
            <Typography variant="subtitle2">{t('analyticsConsent.errorsTitle')}</Typography>
            <Typography variant="body2" sx={{ color: 'text.secondary' }}>
              {t('analyticsConsent.errorsBody')}
            </Typography>
          </Box>
          <Typography variant="body2" sx={{ color: 'text.secondary' }}>
            {t('analyticsConsent.never')}{' '}
            {/* An icon, not the → glyph: fallback fonts draw that arrow below the text's centre. */}
            <Trans
              i18nKey="analyticsBanner.changeAnytimeNote"
              components={{
                arrow: (
                  <ChevronRight
                    size={12}
                    aria-hidden
                    style={{ display: 'inline-block', verticalAlign: 'middle', margin: '0 2px' }}
                  />
                ),
              }}
            />
          </Typography>
        </Stack>
      </DialogContent>
    </ResponsiveDialog>
  )
}
