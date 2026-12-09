import { Box, Button, Chip, Skeleton, Tooltip, Typography, useTheme } from '@mui/material'
import { CircleCheck, CircleMinus, Database, History } from 'lucide-react'
import { useTranslation } from 'react-i18next'
import FileTypeIcon from '../FileTypeIcon'
import { splitPath } from './pathParts'
import { tintChipSx } from '../shared/tones'
import { formatDateShort } from '../../utils/dateUtils'
import type { PathHistoryResponse } from '../../types/archives'

interface FileHistoryHeaderProps {
  path: string
  /** Shown where results span repositories (universal search). */
  repositoryName?: string
  /** The path's history, once loaded: the facts row reads it. */
  history?: PathHistoryResponse
  /** The history request failed and is not being retried. */
  failed?: boolean
  onRetry?: () => void
}

const MONO = 'ui-monospace, SFMono-Regular, Menlo, monospace'

/** The file a history pane is about: what it is, where it lives, and the
 *  few facts that decide a restore (is it still backed up, how many
 *  versions, since when) before the version list. */
export default function FileHistoryHeader({
  path,
  repositoryName,
  history,
  failed = false,
  onRetry,
}: FileHistoryHeaderProps) {
  const { t, i18n } = useTranslation()
  const theme = useTheme()
  const { dir, name } = splitPath(path)
  const folder = dir.replace(/\/$/, '')

  const contentEntries = history?.entries.filter((e) => e.change !== 'removed') ?? []
  const versions = history ? (history.versions ?? contentEntries.length) : null
  // Presence is read from the indexed archives: with the index incomplete,
  // "not in latest" may only mean the latest archive is not indexed yet.
  const coverage = history?.coverage
  const presenceKnown = !coverage || coverage.indexed >= coverage.total
  const firstSeen =
    history?.first_seen ??
    [...(history?.entries ?? [])].sort((a, b) => (a.start < b.start ? -1 : 1))[0]?.start

  return (
    <Box sx={{ mb: 2 }}>
      <Box sx={{ display: 'flex', gap: 1.5, alignItems: 'flex-start' }}>
        <FileTypeIcon name={name} type="file" size={40} />
        <Box sx={{ minWidth: 0, flex: 1 }}>
          <Typography
            variant="h6"
            component="h2"
            sx={{ fontSize: '1.05rem', fontWeight: 650, lineHeight: 1.3, wordBreak: 'break-word' }}
          >
            {name}
          </Typography>
          {folder && (
            <Tooltip title={path} enterDelay={500} placement="bottom-start">
              <Typography
                variant="caption"
                noWrap
                // Cut at the front: the deepest folders identify the file.
                sx={{
                  display: 'block',
                  direction: 'rtl',
                  textAlign: 'left',
                  color: 'text.secondary',
                  fontFamily: MONO,
                }}
              >
                <bdi dir="ltr">{folder}</bdi>
              </Typography>
            </Tooltip>
          )}
        </Box>
      </Box>
      <Box sx={{ display: 'flex', flexWrap: 'wrap', gap: 0.75, mt: 1.5, minHeight: 24 }}>
        {repositoryName && (
          <Chip
            size="small"
            variant="outlined"
            icon={<Database size={13} />}
            label={repositoryName}
            sx={{ maxWidth: 240 }}
          />
        )}
        {!history && failed ? (
          <Box role="alert" sx={{ display: 'flex', alignItems: 'center', gap: 1 }}>
            <Typography variant="caption" sx={{ color: 'error.main' }}>
              {t('archives.files.historyLoadFailed')}
            </Typography>
            {onRetry && (
              <Button size="small" onClick={onRetry} sx={{ minHeight: 24, py: 0 }}>
                {t('archiveContents.retry')}
              </Button>
            )}
          </Box>
        ) : !history ? (
          <Skeleton variant="rounded" width={180} height={24} />
        ) : (
          <>
            {presenceKnown && (
              <Chip
                size="small"
                icon={
                  history.present_in_latest ? <CircleCheck size={13} /> : <CircleMinus size={13} />
                }
                label={
                  history.present_in_latest
                    ? t('archives.files.inLatestBackup')
                    : t('archives.files.notInLatestBackup')
                }
                sx={tintChipSx(theme, history.present_in_latest ? 'success' : 'warning')}
              />
            )}
            {versions != null && versions > 0 && (
              <Chip
                size="small"
                icon={<History size={13} />}
                label={t('archives.files.versionsSince', {
                  count: versions,
                  date: formatDateShort(firstSeen, i18n.language),
                })}
                sx={tintChipSx(theme, 'info')}
              />
            )}
          </>
        )}
      </Box>
    </Box>
  )
}
