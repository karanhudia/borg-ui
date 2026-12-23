import { useRef, useState } from 'react'
import { Trans, useTranslation } from 'react-i18next'
import { Paper, Typography, Button, Stack } from '@mui/material'
import { BarChart3, ChevronRight } from 'lucide-react'
import { settingsAPI } from '../services/api'
import { markConsentSaved, resetOptOutCache, trackConsentResponse } from '../utils/analytics'

interface AnalyticsConsentBannerProps {
  onConsentGiven: () => void
}

export default function AnalyticsConsentBanner({ onConsentGiven }: AnalyticsConsentBannerProps) {
  const { t } = useTranslation()
  // Nothing is pre-set: the answer only exists once one of the buttons is pressed.
  const [saving, setSaving] = useState<boolean | null>(null)
  const [saveFailed, setSaveFailed] = useState(false)
  // A retry after a failed save must not count the same answer twice.
  const tracked = useRef<boolean | null>(null)

  const answer = async (analyticsEnabled: boolean) => {
    setSaving(analyticsEnabled)
    setSaveFailed(false)
    // Track the answer BEFORE saving: a decline turns tracking off once saved.
    if (tracked.current !== analyticsEnabled) {
      trackConsentResponse(analyticsEnabled)
      tracked.current = analyticsEnabled
    }
    try {
      await settingsAPI.updatePreferences({
        analytics_enabled: analyticsEnabled,
        analytics_consent_given: true,
      })
    } catch (error) {
      console.error('Failed to save analytics preference:', error)
      // Stay open so the answer can be saved again without losing this tab's work.
      setSaveFailed(true)
      setSaving(null)
      return
    }
    // Reset cache so tracking respects new preference
    markConsentSaved()
    await resetOptOutCache()
    setSaving(null)
    onConsentGiven()
  }

  return (
    <Paper
      elevation={8}
      sx={{
        position: 'fixed',
        bottom: 24,
        left: '50%',
        transform: 'translateX(-50%)',
        maxWidth: 600,
        width: 'calc(100% - 48px)',
        p: 3,
        zIndex: 1300,
        borderRadius: 2,
      }}
    >
      <Stack spacing={2}>
        <Stack
          direction="row"
          spacing={1.5}
          sx={{
            alignItems: 'center',
          }}
        >
          <BarChart3 size={24} />
          <Typography
            variant="h6"
            sx={{
              fontWeight: 600,
            }}
          >
            {t('analyticsConsent.title')}
          </Typography>
        </Stack>

        <Typography
          variant="body2"
          sx={{
            color: 'text.secondary',
          }}
        >
          {t('analyticsConsent.message')}
        </Typography>

        {saveFailed && (
          <Typography variant="body2" role="alert" sx={{ color: 'error.main' }}>
            {t('analyticsConsent.saveFailed')}
          </Typography>
        )}

        <Stack
          direction={{ xs: 'column-reverse', sm: 'row' }}
          spacing={1.5}
          sx={{ justifyContent: 'flex-end' }}
        >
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

        <Typography
          variant="caption"
          sx={{
            color: 'text.secondary',
          }}
        >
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
    </Paper>
  )
}
