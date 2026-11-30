import { Alert, Box, IconButton, Stack, Tooltip, Typography } from '@mui/material'
import { Copy } from 'lucide-react'
import { useTranslation } from 'react-i18next'
import { toast } from 'react-hot-toast'

export interface SideBySideEntry {
  original: string
  restored: string
  command: string
  // The snapshot's owners could not be read, so the copy leaves files root's.
  owners_unknown?: boolean
}

/** Files root owns could not be restored in place, so they sit next to the
 * originals; one command per entry puts them back. */
export function RestoreSideBySide({ entries }: { entries?: SideBySideEntry[] }) {
  const { t } = useTranslation()
  if (!entries?.length) return null
  const copy = (command: string) =>
    Promise.resolve()
      .then(() => navigator.clipboard.writeText(command))
      .then(() => toast.success(t('restoreJobCard.sideBySide.copied')))
      .catch(() => toast.error(t('restoreJobCard.sideBySide.copyFailed')))
  return (
    <Alert severity="info" variant="outlined" sx={{ mt: 1.5 }}>
      <Typography variant="body2">{t('restoreJobCard.sideBySide.intro')}</Typography>
      <Stack spacing={0.75} sx={{ mt: 1 }}>
        {entries.map((entry) => (
          <Stack key={entry.restored} direction="row" spacing={0.5} sx={{ alignItems: 'center' }}>
            <Box
              component="code"
              sx={{
                flex: 1,
                minWidth: 0,
                fontFamily: 'monospace',
                fontSize: '0.75rem',
                px: 1,
                py: 0.5,
                borderRadius: 1,
                bgcolor: 'action.hover',
                overflowWrap: 'anywhere',
              }}
            >
              {entry.command}
            </Box>
            <Tooltip title={t('restoreJobCard.sideBySide.copy')}>
              <IconButton
                size="small"
                aria-label={t('restoreJobCard.sideBySide.copy')}
                onClick={() => copy(entry.command)}
              >
                <Copy size={14} />
              </IconButton>
            </Tooltip>
          </Stack>
        ))}
      </Stack>
      {entries.some((entry) => entry.owners_unknown) && (
        <Typography variant="body2" sx={{ mt: 1 }}>
          {t('restoreJobCard.sideBySide.ownersUnknown')}
        </Typography>
      )}
    </Alert>
  )
}
