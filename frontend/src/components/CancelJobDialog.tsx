import { useTranslation } from 'react-i18next'
import { DialogContent, DialogActions, Button, Typography } from '@mui/material'
import ResponsiveDialog from './shared/ResponsiveDialog'

interface CancelJobDialogProps {
  open: boolean
  onClose: () => void
  onConfirm: () => void | Promise<void>
  jobId?: string | number
  // The generic job wording unless a caller can say more.
  title?: string
  message?: string
  confirmLabel?: string
  dismissLabel?: string
  // A request in flight: the confirm is disabled so it is not sent twice.
  busy?: boolean
}

export default function CancelJobDialog({
  open,
  onClose,
  onConfirm,
  title,
  message,
  confirmLabel,
  dismissLabel,
  busy = false,
}: CancelJobDialogProps) {
  const { t } = useTranslation()
  return (
    <ResponsiveDialog open={open} onClose={onClose} maxWidth="xs" fullWidth>
      <DialogContent sx={{ pt: 3 }}>
        <Typography variant="h6" gutterBottom>
          {title ?? t('dialogs.cancelJob.title')}
        </Typography>
        <Typography
          variant="body2"
          sx={{
            color: 'text.secondary',
          }}
        >
          {message ?? t('dialogs.cancelJob.message')}
        </Typography>
      </DialogContent>
      <DialogActions>
        <Button onClick={onClose} disabled={busy}>
          {dismissLabel ?? t('common.buttons.cancel')}
        </Button>
        <Button
          onClick={onConfirm}
          color="error"
          variant="contained"
          disabled={busy}
          sx={{ boxShadow: '0 2px 8px rgba(220,38,38,0.35)' }}
        >
          {busy
            ? t('dialogs.cancelJob.cancelling')
            : (confirmLabel ?? t('dialogs.cancelJob.confirm'))}
        </Button>
      </DialogActions>
    </ResponsiveDialog>
  )
}
