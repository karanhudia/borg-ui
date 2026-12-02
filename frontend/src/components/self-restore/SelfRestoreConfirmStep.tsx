import { Alert, CircularProgress, Stack, Typography } from '@mui/material'
import { useTranslation } from 'react-i18next'

export interface SelfRestoreConfirmStepProps {
  archive: string
  restarting?: boolean
  stuck?: boolean
  error?: string | null
}

/** Step 3: what is replaced, then the restart. */
export function SelfRestoreConfirmStep({
  archive,
  restarting,
  stuck,
  error,
}: SelfRestoreConfirmStepProps) {
  const { t } = useTranslation()
  if (restarting) {
    return (
      <Stack spacing={2} sx={{ alignItems: 'center', py: 4 }} aria-live="polite">
        <CircularProgress />
        <Typography sx={{ fontWeight: 600 }}>{t('selfRestore.restarting')}</Typography>
        <Typography variant="body2" sx={{ color: 'text.secondary', textAlign: 'center' }}>
          {t(stuck ? 'selfRestore.restartSlow' : 'selfRestore.restartingBody')}
        </Typography>
      </Stack>
    )
  }
  return (
    <Stack spacing={2}>
      <Typography variant="body2">{t('selfRestore.confirm.summary', { archive })}</Typography>
      <Alert severity="warning" variant="outlined">
        {t('selfRestore.confirm.replaces')}
      </Alert>
      <Alert severity="info" variant="outlined">
        {t('selfRestore.confirm.oldInstance')}
      </Alert>
      {error && (
        <Alert severity="error" variant="outlined" role="alert">
          {error}
        </Alert>
      )}
    </Stack>
  )
}
