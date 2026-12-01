import { useState } from 'react'
import { Box, Button, Stack, Typography } from '@mui/material'
import { KeyRound } from 'lucide-react'
import { useTranslation } from 'react-i18next'
import { formatDistance } from 'date-fns'
import SettingsCard from '../SettingsCard'
import { parseBackendDate } from '../../utils/dateUtils'
import RecoveryKitDialog from './RecoveryKitDialog'

export interface RecoveryKitSectionProps {
  downloadedAt: string | null
  current: boolean
  now?: Date
}

/** Settings > Export/Import: download a new kit at any time. */
export function RecoveryKitSection({ downloadedAt, current, now }: RecoveryKitSectionProps) {
  const { t } = useTranslation()
  const [open, setOpen] = useState(false)
  // Render must stay pure (react/purity), and a Settings visit is short:
  // "3 days ago" does not drift while the page is open. A kit saved after
  // the page opened reads as just saved, never as in the future.
  const [mountedAt] = useState(() => new Date())
  const savedAt = downloadedAt ? parseBackendDate(downloadedAt) : null
  const reference = now ?? (savedAt && savedAt > mountedAt ? savedAt : mountedAt)
  const last = savedAt
    ? t(current ? 'recoveryKit.lastSaved' : 'recoveryKit.lastSavedStale', {
        when: formatDistance(savedAt, reference, { addSuffix: true }),
      })
    : t('recoveryKit.neverSaved')
  return (
    <Box sx={{ mb: 4 }}>
      <Box sx={{ display: 'flex', alignItems: 'center', mb: 1 }}>
        <KeyRound size={24} style={{ marginRight: 8 }} aria-hidden />
        <Typography variant="h6" sx={{ fontWeight: 600 }}>
          {t('recoveryKit.sectionTitle')}
        </Typography>
      </Box>
      <Typography variant="body2" sx={{ color: 'text.secondary', mb: 2 }}>
        {t('recoveryKit.sectionBody')}
      </Typography>
      <SettingsCard>
        <Stack
          direction={{ xs: 'column', sm: 'row' }}
          spacing={2}
          sx={{ alignItems: { sm: 'center' }, justifyContent: 'space-between' }}
        >
          <Typography variant="body2">{last}</Typography>
          <Button
            variant="outlined"
            onClick={() => setOpen(true)}
            sx={{ minHeight: 40, flexShrink: 0, alignSelf: { xs: 'flex-start' } }}
          >
            {t('recoveryKit.downloadNew')}
          </Button>
        </Stack>
      </SettingsCard>
      <RecoveryKitDialog open={open} onClose={() => setOpen(false)} />
    </Box>
  )
}
