import { Alert, CircularProgress, Stack, Typography } from '@mui/material'
import { History } from 'lucide-react'
import { useTranslation } from 'react-i18next'
import { format } from 'date-fns'
import QuickStartChoiceCard from '../quick-start/QuickStartChoiceCard'
import { parseBackendDate } from '../../utils/dateUtils'
import type { RestorableArchive } from './types'

export interface SelfRestoreSnapshotStepProps {
  archives: RestorableArchive[]
  selected: string | null
  /** Still listing (from the dashboard, the list loads on this step). */
  busy?: boolean
  error?: string | null
  onSelect: (archive: string) => void
}

/** Step 2: which snapshot of Borg UI to bring back. Newer ones can't be picked. */
export function SelfRestoreSnapshotStep({
  archives,
  selected,
  busy,
  error,
  onSelect,
}: SelfRestoreSnapshotStepProps) {
  const { t } = useTranslation()
  if (error) {
    return (
      <Alert severity="error" variant="outlined" role="alert">
        {error}
      </Alert>
    )
  }
  if (busy && archives.length === 0) {
    return (
      <Stack direction="row" spacing={1.5} sx={{ alignItems: 'center', py: 2 }}>
        <CircularProgress size={18} />
        <Typography variant="body2">{t('selfRestore.opening')}</Typography>
      </Stack>
    )
  }
  if (archives.length === 0) {
    return (
      <Alert severity="info" variant="outlined">
        {t('selfRestore.snapshot.none')}
      </Alert>
    )
  }
  return (
    <Stack spacing={1.25}>
      <Typography variant="body2" sx={{ color: 'text.secondary' }}>
        {t('selfRestore.snapshot.body')}
      </Typography>
      <Stack role="radiogroup" aria-label={t('selfRestore.steps.snapshot')} spacing={1}>
        {archives.map((archive) => (
          <QuickStartChoiceCard
            key={archive.archive}
            icon={<History size={18} />}
            title={
              archive.created_at
                ? format(parseBackendDate(archive.created_at), 'PPpp')
                : archive.archive
            }
            description={
              archive.compatible
                ? t('selfRestore.snapshot.madeBy', { version: archive.borg_ui_version })
                : t(
                    archive.reason_key ?? 'backend.errors.thisMachine.newerBackup',
                    archive.reason_params
                  )
            }
            selected={selected === archive.archive}
            disabled={!archive.compatible}
            onSelect={() => onSelect(archive.archive)}
          />
        ))}
      </Stack>
    </Stack>
  )
}
