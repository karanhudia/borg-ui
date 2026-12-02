import { useRef } from 'react'
import { Alert, Box, Button, Link, Stack, TextField, Typography } from '@mui/material'
import { FileKey2 } from 'lucide-react'
import { useTranslation } from 'react-i18next'
import type { RestoreSource } from './types'

export interface SelfRestoreKitStepProps {
  source: RestoreSource
  error?: string | null
  onChange: (source: RestoreSource) => void
}

/** Step 1: the recovery kit and its code, or a repository typed in by hand. */
export function SelfRestoreKitStep({ source, error, onChange }: SelfRestoreKitStepProps) {
  const { t } = useTranslation()
  const input = useRef<HTMLInputElement>(null)
  return (
    <Stack spacing={2.5}>
      {source.kind === 'kit' && (
        <>
          <Typography variant="body2" sx={{ color: 'text.secondary' }}>
            {t('selfRestore.kit.body')}
          </Typography>
          <Box>
            <input
              ref={input}
              type="file"
              accept=".borgkit,application/json"
              hidden
              data-testid="kit-file"
              onChange={(event) => onChange({ ...source, file: event.target.files?.[0] ?? null })}
            />
            <Stack direction="row" spacing={1.5} sx={{ alignItems: 'center', flexWrap: 'wrap' }}>
              <Button
                variant="outlined"
                startIcon={<FileKey2 size={16} />}
                onClick={() => input.current?.click()}
                sx={{ minHeight: 40 }}
              >
                {t('selfRestore.kit.choose')}
              </Button>
              <Typography variant="body2" sx={{ color: 'text.secondary', minWidth: 0 }} noWrap>
                {source.file?.name ?? t('selfRestore.kit.noFile')}
              </Typography>
            </Stack>
          </Box>
          <TextField
            label={t('selfRestore.kit.code')}
            value={source.code}
            onChange={(event) => onChange({ ...source, code: event.target.value })}
            autoComplete="off"
            spellCheck={false}
            placeholder="XXXX-XXXX-XXXX-XXXX-XXXX-XXXX"
            slotProps={{ htmlInput: { style: { fontFamily: 'ui-monospace, Menlo, monospace' } } }}
            fullWidth
          />
          <Link
            component="button"
            type="button"
            variant="body2"
            onClick={() => onChange({ kind: 'manual', path: '', passphrase: '' })}
            sx={{ alignSelf: 'flex-start' }}
          >
            {t('selfRestore.kit.useRepository')}
          </Link>
        </>
      )}
      {source.kind === 'manual' && (
        <>
          <Typography variant="body2" sx={{ color: 'text.secondary' }}>
            {t('selfRestore.manual.body')}
          </Typography>
          <TextField
            label={t('selfRestore.manual.path')}
            value={source.path}
            onChange={(event) => onChange({ ...source, path: event.target.value })}
            autoComplete="off"
            fullWidth
          />
          <TextField
            label={t('selfRestore.manual.passphrase')}
            type="password"
            value={source.passphrase}
            onChange={(event) => onChange({ ...source, passphrase: event.target.value })}
            autoComplete="off"
            fullWidth
          />
          <Link
            component="button"
            type="button"
            variant="body2"
            onClick={() => onChange({ kind: 'kit', file: null, code: '' })}
            sx={{ alignSelf: 'flex-start' }}
          >
            {t('selfRestore.manual.useKit')}
          </Link>
        </>
      )}
      {error && (
        <Alert severity="error" variant="outlined" role="alert">
          {error}
        </Alert>
      )}
    </Stack>
  )
}
