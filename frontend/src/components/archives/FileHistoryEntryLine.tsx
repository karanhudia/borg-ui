import { Box, Chip, Tooltip, Typography, useTheme } from '@mui/material'
import { Download, Eye, GitCompare, RotateCcw } from 'lucide-react'
import { useTranslation } from 'react-i18next'
import ChangeBadge from './ChangeBadge'
import { changeColor } from './changeStyle'
import ToneIconButton from '../shared/ToneIconButton'
import { tintChipSx } from '../shared/tones'
import { formatBytes, formatRelativeIntl, parseBackendDate } from '../../utils/dateUtils'
import type { HistoryEntry } from '../../types/archives'
import type { PeekBlock } from './filePeek'

interface FileHistoryEntryLineProps {
  entry: HistoryEntry
  /** The oldest `added` entry: the version the path first appeared in. */
  isFirst: boolean
  /** The newest version that still holds the file. */
  isLatest?: boolean
  onRestore?: (entry: HistoryEntry) => void
  /** Given when this version has content the peek can open. */
  onView?: (entry: HistoryEntry) => void
  /** Given when an earlier version exists to compare with. */
  onCompare?: (entry: HistoryEntry) => void
  /** Given when this version holds the file's bytes. */
  onDownload?: (entry: HistoryEntry) => void
  /** Why View is disabled, when it is. */
  peekBlock?: PeekBlock | null
}

const peekBlockKey: Record<PeekBlock, string> = {
  too_large: 'archives.files.peek.tooLarge',
  size_unknown: 'archives.files.peek.sizeUnknown',
}

const BADGE = 22

/** One version of a path in the history panel, and in its locked preview.
 *  When the version was taken leads; the archive name is the footnote. */
export default function FileHistoryEntryLine({
  entry,
  isFirst,
  isLatest = false,
  onRestore,
  onView,
  onCompare,
  onDownload,
  peekBlock = null,
}: FileHistoryEntryLineProps) {
  const { t, i18n } = useTranslation()
  const theme = useTheme()
  const change = isFirst ? 'added' : entry.change === 'summary' ? 'modified' : entry.change
  const detail = isFirst
    ? t('archives.files.firstSeen')
    : t(`archives.changes.${entry.change === 'summary' ? 'modified' : entry.change}`)
  const size =
    entry.change === 'modified' && !isFirst
      ? `${formatBytes(entry.size_before)} → ${formatBytes(entry.size_after)}`
      : entry.size_after != null
        ? formatBytes(entry.size_after)
        : null
  const when = parseBackendDate(entry.start)
  return (
    <Box
      sx={{
        position: 'relative',
        display: 'grid',
        gridTemplateColumns: `${BADGE}px minmax(0, 1fr) auto`,
        columnGap: 1.75,
        alignItems: 'start',
        py: 1.5,
        // The rail joins one version's mark to the next, so the list reads
        // as one file's timeline rather than separate rows.
        '&::before': {
          content: '""',
          position: 'absolute',
          left: BADGE / 2 - 1,
          top: `calc(12px + ${BADGE + 6}px)`,
          bottom: -12,
          width: 2,
          borderRadius: 1,
          bgcolor: 'divider',
        },
        '&:last-of-type::before': { display: 'none' },
      }}
    >
      <Box sx={{ pt: 0.25 }}>
        <ChangeBadge change={change} size={BADGE} />
      </Box>
      <Box sx={{ minWidth: 0 }}>
        <Box sx={{ display: 'flex', alignItems: 'center', gap: 1, flexWrap: 'wrap' }}>
          <Typography
            component="time"
            dateTime={when.toISOString()}
            variant="body2"
            sx={{ fontWeight: 600, fontVariantNumeric: 'tabular-nums' }}
          >
            {when.toLocaleString(undefined, {
              day: 'numeric',
              month: 'short',
              year: 'numeric',
              hour: 'numeric',
              minute: '2-digit',
            })}
          </Typography>
          {isLatest && (
            <Chip
              size="small"
              label={t('archives.files.latestVersion')}
              sx={{ ...tintChipSx(theme, 'primary'), height: 20, fontSize: '0.7rem' }}
            />
          )}
        </Box>
        <Typography variant="caption" sx={{ color: 'text.secondary', display: 'block' }}>
          {formatRelativeIntl(entry.start, i18n.language)}
          <Box component="span" sx={{ mx: 0.75 }}>
            ·
          </Box>
          <Box component="span" sx={{ color: changeColor(theme, change), fontWeight: 600 }}>
            {detail}
          </Box>
          {size && (
            <>
              <Box component="span" sx={{ mx: 0.75 }}>
                ·
              </Box>
              <Box component="span" sx={{ fontVariantNumeric: 'tabular-nums' }}>
                {size}
              </Box>
            </>
          )}
        </Typography>
        <Tooltip title={entry.archive_name} enterDelay={500} placement="bottom-start">
          <Typography
            variant="caption"
            noWrap
            sx={{
              display: 'block',
              mt: 0.25,
              color: 'text.secondary',
              opacity: 0.85,
              fontFamily: 'ui-monospace, SFMono-Regular, Menlo, monospace',
              fontSize: '0.7rem',
            }}
          >
            {entry.archive_name}
          </Typography>
        </Tooltip>
      </Box>
      <Box sx={{ display: 'flex', gap: 0.5, alignItems: 'center' }}>
        {onView && (
          <ToneIconButton
            icon={Eye}
            tone="info"
            label={t('archives.files.peek.view')}
            disabled={peekBlock !== null}
            disabledReason={peekBlock ? t(peekBlockKey[peekBlock]) : undefined}
            onClick={() => onView(entry)}
          />
        )}
        {onCompare && (
          <ToneIconButton
            icon={GitCompare}
            tone="secondary"
            label={t('archives.files.peek.compare')}
            onClick={() => onCompare(entry)}
          />
        )}
        {onDownload && (
          <ToneIconButton
            icon={Download}
            tone="primary"
            label={t('archives.files.downloadVersion')}
            onClick={() => onDownload(entry)}
          />
        )}
        {onRestore && (
          <ToneIconButton
            icon={RotateCcw}
            tone="success"
            emphasis
            label={t('archives.files.peek.restore')}
            onClick={() => onRestore(entry)}
          />
        )}
      </Box>
    </Box>
  )
}
