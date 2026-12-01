import { useEffect, useState } from 'react'
import {
  Alert,
  Box,
  Button,
  Checkbox,
  CircularProgress,
  DialogActions,
  DialogContent,
  DialogTitle,
  FormControlLabel,
  IconButton,
  Stack,
  Tooltip,
  Typography,
} from '@mui/material'
import { alpha } from '@mui/material/styles'
import { Copy, Download, KeyRound } from 'lucide-react'
import { useTranslation } from 'react-i18next'
import { toast } from 'react-hot-toast'
import ResponsiveDialog from '../shared/ResponsiveDialog'
import { useRecoveryKit, type RecoveryKit } from './useRecoveryKit'

export interface RecoveryKitDialogViewProps {
  open: boolean
  kit?: RecoveryKit
  loading?: boolean
  error?: string | null
  saving?: boolean
  onRetry: () => void
  onDownload: (kit: RecoveryKit) => void
  onClose: () => void
}

function CodeBox({ code }: { code: string }) {
  const { t } = useTranslation()
  const copy = () =>
    Promise.resolve()
      .then(() => navigator.clipboard.writeText(code))
      .then(() => toast.success(t('recoveryKit.copied')))
      .catch(() => toast.error(t('recoveryKit.copyFailed')))
  return (
    <Stack
      direction="row"
      spacing={1}
      sx={(theme) => ({
        alignItems: 'center',
        justifyContent: 'space-between',
        border: `1px solid ${theme.palette.divider}`,
        bgcolor: alpha(theme.palette.primary.main, 0.06),
        borderRadius: 2,
        px: 2,
        py: 1.5,
      })}
    >
      <Typography
        data-testid="recovery-code"
        sx={{
          fontFamily: 'ui-monospace, SFMono-Regular, Menlo, monospace',
          fontSize: { xs: '1rem', sm: '1.125rem' },
          fontWeight: 600,
          letterSpacing: '0.06em',
          fontVariantNumeric: 'tabular-nums',
          wordBreak: 'break-word',
          userSelect: 'all',
        }}
      >
        {code}
      </Typography>
      <Tooltip title={t('recoveryKit.copy')}>
        <IconButton aria-label={t('recoveryKit.copy')} onClick={copy} sx={{ flexShrink: 0 }}>
          <Copy size={18} />
        </IconButton>
      </Tooltip>
    </Stack>
  )
}

export function RecoveryKitDialogView(props: RecoveryKitDialogViewProps) {
  const { open, kit, loading, error, saving } = props
  const { t } = useTranslation()
  const [confirmed, setConfirmed] = useState(false)
  // A new code means a new promise to keep it.
  useEffect(() => setConfirmed(false), [kit?.code, open])

  return (
    <ResponsiveDialog open={open} onClose={props.onClose} maxWidth="sm" fullWidth>
      <DialogTitle sx={{ display: 'flex', alignItems: 'center', gap: 1 }}>
        <KeyRound size={20} aria-hidden />
        {t('recoveryKit.title')}
      </DialogTitle>
      <DialogContent>
        <Stack spacing={2}>
          <Typography variant="body2" sx={{ color: 'text.secondary', lineHeight: 1.6 }}>
            {t('recoveryKit.body')}
          </Typography>
          {loading && (
            <Stack direction="row" spacing={1.5} sx={{ alignItems: 'center', py: 1.5 }}>
              <CircularProgress size={18} />
              <Typography variant="body2">{t('recoveryKit.preparing')}</Typography>
            </Stack>
          )}
          {error && !loading && (
            <Alert
              severity="error"
              variant="outlined"
              action={
                <Button color="inherit" size="small" onClick={props.onRetry}>
                  {t('recoveryKit.retry')}
                </Button>
              }
            >
              {error}
            </Alert>
          )}
          {kit && !loading && (
            <>
              <Box>
                <Typography
                  component="p"
                  sx={{ fontSize: '0.75rem', fontWeight: 600, color: 'text.secondary', mb: 0.75 }}
                >
                  {t('recoveryKit.codeLabel')}
                </Typography>
                <CodeBox code={kit.code} />
              </Box>
              <Typography variant="body2" sx={{ lineHeight: 1.6 }}>
                {t('recoveryKit.codeHint')}
              </Typography>
              <FormControlLabel
                control={
                  <Checkbox
                    checked={confirmed}
                    onChange={(event) => setConfirmed(event.target.checked)}
                  />
                }
                label={t('recoveryKit.confirm')}
              />
            </>
          )}
        </Stack>
      </DialogContent>
      <DialogActions sx={{ px: 3, pb: 2.5 }}>
        <Button onClick={props.onClose} sx={{ minHeight: 40 }}>
          {t('common.buttons.cancel')}
        </Button>
        <Button
          variant="contained"
          startIcon={<Download size={16} />}
          disabled={!kit || !confirmed || loading || saving}
          onClick={() => kit && props.onDownload(kit)}
          sx={{ minHeight: 40 }}
        >
          {t('recoveryKit.download')}
        </Button>
      </DialogActions>
    </ResponsiveDialog>
  )
}

/** Makes a new kit each time it opens; marks it saved on download. */
export default function RecoveryKitDialog({
  open,
  onClose,
}: {
  open: boolean
  onClose: () => void
}) {
  const { create, save } = useRecoveryKit()
  const { mutate, reset } = create
  useEffect(() => {
    if (open) mutate()
    else reset()
  }, [open, mutate, reset])
  return (
    <RecoveryKitDialogView
      open={open}
      kit={create.data}
      loading={create.isPending}
      error={create.error}
      saving={save.isPending}
      onRetry={() => mutate()}
      onDownload={(kit) => save.mutate(kit, { onSuccess: onClose })}
      onClose={onClose}
    />
  )
}
