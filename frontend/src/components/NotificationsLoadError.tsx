import { useTranslation } from 'react-i18next'
import { Alert, Button } from '@mui/material'

/** A failed notifications read, with a way to try again. */
export default function NotificationsLoadError({ onRetry }: { onRetry: () => void }) {
  const { t } = useTranslation()
  return (
    <Alert
      severity="error"
      sx={{ mb: 3 }}
      action={
        <Button color="inherit" size="small" onClick={onRetry}>
          {t('notifications.retry')}
        </Button>
      }
    >
      {t('notifications.loadFailed')}
    </Alert>
  )
}
