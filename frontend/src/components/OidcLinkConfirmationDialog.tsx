import {
  Button,
  CircularProgress,
  DialogActions,
  DialogContent,
  DialogTitle,
  Typography,
} from '@mui/material'
import { useTranslation } from 'react-i18next'
import ResponsiveDialog from './shared/ResponsiveDialog'

type Props = {
  identity: string | null
  username: string
  isPending: boolean
  onCancel: () => void
  onConfirm: () => void
}

export default function OidcLinkConfirmationDialog({
  identity,
  username,
  isPending,
  onCancel,
  onConfirm,
}: Props) {
  const { t } = useTranslation()
  return (
    <ResponsiveDialog
      open={identity !== null}
      onClose={onCancel}
      fullWidth
      maxWidth="xs"
      footer={
        <DialogActions sx={{ px: { xs: 2, sm: 3 }, py: 1.5 }}>
          <Button onClick={onCancel}>{t('common.buttons.cancel')}</Button>
          <Button
            variant="contained"
            disabled={isPending}
            onClick={onConfirm}
            startIcon={isPending ? <CircularProgress size={14} /> : null}
          >
            {t('settings.account.security.ssoLinkConfirmButton')}
          </Button>
        </DialogActions>
      }
    >
      <DialogTitle>{t('settings.account.security.ssoLinkConfirmTitle')}</DialogTitle>
      <DialogContent>
        <Typography variant="body2">
          {t('settings.account.security.ssoLinkConfirmDescription', {
            identity: identity || '',
            username,
          })}
        </Typography>
      </DialogContent>
    </ResponsiveDialog>
  )
}
