import {
  Box,
  Button,
  CircularProgress,
  DialogActions,
  DialogContent,
  DialogTitle,
  Typography,
} from '@mui/material'
import { useEffect, useRef } from 'react'
import { useQuery } from '@tanstack/react-query'
import { useTranslation } from 'react-i18next'
import ResponsiveDialog from '../shared/ResponsiveDialog'
import CodeEditor from '../shared/CodeEditor'
import CodeDiffView from '../shared/CodeDiffView'
import { BorgApiClient } from '../../services/borgApi/client'
import { parseBackendDate } from '../../utils/dateUtils'
import { useAnalytics } from '../../hooks/useAnalytics'
import { PEEK_MAX_BYTES, decodePeekText, peekArchiveRef, type PeekRepository } from './filePeek'
import type { HistoryEntry } from '../../types/archives'

interface FilePeekDialogProps {
  open: boolean
  onClose: () => void
  repository: PeekRepository
  path: string
  entry: HistoryEntry
  /** Set to compare `entry` with this older version. */
  previous: HistoryEntry | null
  onRestore?: (entry: HistoryEntry) => void
}

/** One archived version as text: `null` when it is not text. */
function useVersionText(
  repository: PeekRepository,
  path: string,
  entry: HistoryEntry | null,
  enabled: boolean
) {
  return useQuery({
    queryKey: ['file-peek', repository.id, entry?.borg_id, path],
    queryFn: async (): Promise<{ text: string | null; tooLarge?: boolean }> => {
      // The index's size can be stale (a truncated listing skips a change),
      // so the cap is enforced on the bytes themselves: stop the download as
      // soon as it outgrows it.
      const controller = new AbortController()
      const tooLarge = { text: null, tooLarge: true }
      try {
        const response = await new BorgApiClient(repository).fetchArchiveFile(
          peekArchiveRef(repository, entry as HistoryEntry),
          path,
          {
            signal: controller.signal,
            onDownloadProgress: (event) => {
              if (Math.max(event.loaded, event.total ?? 0) > PEEK_MAX_BYTES) controller.abort()
            },
          }
        )
        const data = response.data as Blob
        if (data.size > PEEK_MAX_BYTES) return tooLarge
        return { text: decodePeekText(await data.arrayBuffer()) }
      } catch (error) {
        if (controller.signal.aborted) return tooLarge
        throw error
      }
    },
    enabled: enabled && entry !== null,
    retry: false,
    // An archived version never changes.
    staleTime: Infinity,
  })
}

const when = (entry: HistoryEntry) => parseBackendDate(entry.start).toLocaleString()

/** View one archived version of a small text file, or diff it against the
 *  version before it (spec 6.10). */
export default function FilePeekDialog({
  open,
  onClose,
  repository,
  path,
  entry,
  previous,
  onRestore,
}: FilePeekDialogProps) {
  const { t } = useTranslation()
  const current = useVersionText(repository, path, entry, open)
  const older = useVersionText(repository, path, previous, open)
  const versions = previous ? [older, current] : [current]
  // Sizes come from the index and can be stale, so a version over the cap or
  // one that fails to load is reported (never the path): it shows whether the
  // capped-download approach needs a server-side limit after all.
  const { trackArchive, EventAction } = useAnalytics()
  const outcome = versions.some((v) => v.isError)
    ? 'failed'
    : versions.some((v) => v.data?.tooLarge)
      ? 'over_cap'
      : null
  const reported = useRef(false)
  useEffect(() => {
    if (!outcome || reported.current) return
    reported.current = true
    trackArchive(EventAction.VIEW, undefined, { surface: 'archive_file_history', outcome })
  }, [outcome, trackArchive, EventAction])
  const name = path.split('/').filter(Boolean).pop() || path

  let body
  if (versions.some((v) => v.isError)) {
    body = t('archives.files.peek.failed')
  } else if (versions.some((v) => v.isPending)) {
    body = (
      <Box sx={{ display: 'flex', justifyContent: 'center', py: 6 }}>
        <CircularProgress size={28} />
      </Box>
    )
  } else if (versions.some((v) => v.data?.tooLarge)) {
    body = t('archives.files.peek.tooLarge')
  } else if (versions.some((v) => v.data?.text == null)) {
    body = t('archives.files.peek.notText')
  } else if (previous) {
    body = (
      <CodeDiffView
        original={older.data?.text ?? ''}
        modified={current.data?.text ?? ''}
        path={path}
      />
    )
  } else if (current.data?.text === '') {
    body = t('archives.files.peek.empty')
  } else {
    body = (
      <CodeEditor value={current.data?.text ?? ''} readOnly path={`peek/${name}`} height="60vh" />
    )
  }

  return (
    <ResponsiveDialog
      open={open}
      onClose={onClose}
      maxWidth="lg"
      fullWidth
      footer={
        <DialogActions>
          {onRestore && (
            <Button
              onClick={() => {
                onRestore(entry)
                onClose()
              }}
            >
              {t('archives.files.peek.restore')}
            </Button>
          )}
          <Button variant="contained" onClick={onClose}>
            {t('common.buttons.close')}
          </Button>
        </DialogActions>
      }
    >
      <DialogTitle sx={{ pb: 0.5 }}>
        <Typography component="span" variant="h6" sx={{ wordBreak: 'break-all' }}>
          {name}
        </Typography>
        <Typography variant="body2" sx={{ color: 'text.secondary' }}>
          {previous ? `${when(previous)} → ${when(entry)}` : when(entry)}
        </Typography>
      </DialogTitle>
      <DialogContent>
        {typeof body === 'string' ? (
          <Typography variant="body2" sx={{ color: 'text.secondary', py: 4, textAlign: 'center' }}>
            {body}
          </Typography>
        ) : (
          body
        )}
      </DialogContent>
    </ResponsiveDialog>
  )
}
