import { useMemo, useState } from 'react'
import { Box, Typography } from '@mui/material'
import { useTranslation } from 'react-i18next'
import { useQuery } from '@tanstack/react-query'
import UpgradePrompt from '../UpgradePrompt'
import FileHistoryEntryLine from './FileHistoryEntryLine'
import FileHistoryHeader from './FileHistoryHeader'
import FileHistoryPreview from './FileHistoryPreview'
import FilePeekDialog from './FilePeekDialog'
import {
  canPeekPath,
  hasContent,
  peekArchiveRef,
  peekState,
  previousVersions,
  type PeekRepository,
} from './filePeek'
import { useAnalytics } from '../../hooks/useAnalytics'
import { archivesAPI } from '../../services/api'
import { formatDateShort } from '../../utils/dateUtils'
import { downloadArchiveFile } from '../../utils/downloadArchiveFile'
import type { HistoryEntry } from '../../types/archives'

interface FileHistoryPanelProps {
  repositoryId: number
  path: string | null
  /** Omit when the user cannot restore from this repository. */
  onRestoreEntry?: (entry: HistoryEntry) => void
  /** Given, small text versions can be viewed and compared (spec 6.10). */
  repository?: PeekRepository
  /** Given, the pane opens with the file's name, folder and key facts. */
  header?: { repositoryName?: string }
}

function FileHistoryPanelContent({
  repositoryId,
  path,
  onRestoreEntry,
  repository,
}: FileHistoryPanelProps) {
  const { t } = useTranslation()
  const { trackArchive, EventAction } = useAnalytics()
  const [peek, setPeek] = useState<{ entry: HistoryEntry; previous: HistoryEntry | null } | null>(
    null
  )
  const openPeek = (entry: HistoryEntry, previous: HistoryEntry | null) => {
    setPeek({ entry, previous })
    // Never the path: only which view was opened.
    trackArchive(EventAction.VIEW, undefined, {
      surface: 'archive_file_history',
      mode: previous ? 'compare' : 'view',
    })
  }

  const { data } = usePathHistory(repositoryId, path)
  const download = (entry: HistoryEntry) => {
    if (!repository || !path) return
    trackArchive(EventAction.DOWNLOAD, undefined, {
      operation: 'download_archive_file',
      surface: 'archive_file_history',
    })
    void downloadArchiveFile(repository, peekArchiveRef(repository, entry), path, {
      totalSize: entry.size_after ?? undefined,
    })
  }
  // An image or a PDF never reads as text: no View at all, rather than one
  // that opens on "cannot be shown".
  const peekable = !!repository && !!path && canPeekPath(path)

  // The path's own series, when its entries all belong to one (a Borg 2
  // repository can hold several): the older-archive count and the coverage
  // caption are statements about that series. Spread over several, or with
  // no entries at all, the repository-wide coverage stands.
  const series = useMemo(() => {
    if (!data) return null
    const names = new Set([
      ...data.entries.map((entry) => entry.series),
      ...data.present.map((range) => range.series),
    ])
    return names.size === 1 ? [...names][0] : null
  }, [data])

  const { data: seriesArchives } = useQuery({
    queryKey: ['archive-series-for-history', repositoryId, series],
    queryFn: () =>
      archivesAPI.listStored(repositoryId, { series: series as string }).then((res) => res.data),
    enabled: !!series,
  })

  // "Not present in N older archives" is a statement about the archives of
  // the path's series older than its first sighting, so it needs exactly
  // those indexed, not the whole repository (a backup that just landed is
  // still pending and says nothing about the past).
  // Older by archive time, the id only as the tie-breaker: a listing can
  // add an archive with an earlier start under a larger id.
  const { notPresentOlderCount, olderArchivesIndexed } = useMemo(() => {
    if (!data || !seriesArchives) return { notPresentOlderCount: 0, olderArchivesIndexed: true }
    const firstSeen = new Set(data.present.map((range) => range.from_archive_id))
    const byAge = [...seriesArchives.archives].sort((a, b) =>
      a.start < b.start ? -1 : a.start > b.start ? 1 : a.id - b.id
    )
    const earliestPresent = byAge.findIndex((row) => firstSeen.has(row.id))
    if (earliestPresent < 0) return { notPresentOlderCount: 0, olderArchivesIndexed: true }
    const older = byAge.slice(0, earliestPresent)
    return {
      notPresentOlderCount: older.length,
      olderArchivesIndexed: older.every((row) => row.history_state === 'indexed'),
    }
  }, [data, seriesArchives])

  const entries = data?.entries ?? []
  // Community reads how many versions of this file the index holds and the
  // window they cover; the versions themselves are Pro.
  const locked = data?.detail_locked === true
  // What the answer is based on. With nothing indexed the entries say
  // nothing about the path; with a partial index they cover the indexed
  // archives only, so "no earlier archive contains this path" is only true
  // once every archive is indexed. The route's coverage counts the whole
  // repository; once the path's series is known, its own archives decide
  // (the listing carries their states), since every statement below is
  // about that series. A `skipped` archive is uncovered like a `pending`
  // one: on an agent's repository it never gets indexed (the capability
  // says so), on a server's it is a leftover the next listing reopens.
  // Only `indexed` and `total` are re-scoped; `exhausted` is read below
  // from the repository-wide object alone.
  const coverage = useMemo(() => {
    const repositoryWide = data?.coverage
    if (!repositoryWide || !seriesArchives) return repositoryWide
    const rows = seriesArchives.archives
    return {
      ...repositoryWide,
      indexed: rows.filter((row) => row.history_state === 'indexed').length,
      total: rows.length,
    }
  }, [data, seriesArchives])
  // Entries can outlive a reset of the archive states (a series rename puts
  // every archive back to pending without deleting its rows), so the
  // "nothing indexed" answer is given only when there is nothing to show.
  const nothingIndexed =
    coverage != null && coverage.total > 0 && coverage.indexed === 0 && entries.length === 0
  // Entries with nothing indexed (a series reset left them) still get the
  // caption: "0 of N" is what they are based on.
  const partiallyIndexed = coverage != null && coverage.indexed < coverage.total
  const fullyIndexed = coverage == null || coverage.indexed >= coverage.total
  const sortedEntries = [...entries].sort((a, b) => (a.start < b.start ? 1 : -1))
  const previousOf = useMemo(() => previousVersions(data?.entries ?? []), [data])
  const firstAddedId = [...entries]
    .filter((e) => e.change === 'added')
    .sort((a, b) => (a.start < b.start ? -1 : 1))[0]?.archive_id

  // With nothing to show for the path on an agent's repository, the reason
  // comes first: no index at all, or one that stays partial (whatever was
  // indexed on the server before the move stays, nothing is added). Only a
  // complete index says the path is absent.
  const unavailableForAgent =
    coverage != null &&
    coverage.capability === 'agent_unsupported' &&
    entries.length === 0 &&
    coverage.indexed < coverage.total
  if (data && (nothingIndexed || unavailableForAgent)) {
    return (
      <Box>
        <Typography variant="body2" sx={{ color: 'text.secondary' }}>
          {unavailableForAgent
            ? t('archives.files.historyUnavailableAgent')
            : data.coverage != null && data.coverage.exhausted >= data.coverage.total
              ? // the executor has given up on every archive: not "yet"
                t('archives.files.historyFailed')
              : t('archives.files.historyNotIndexed')}
        </Typography>
      </Box>
    )
  }

  if (locked) {
    const versions = data?.versions ?? 0
    return (
      <Box>
        {versions === 0 ? (
          <Typography variant="body2" sx={{ color: 'text.secondary', mb: 1 }}>
            {t('archives.files.historyEmpty')}
          </Typography>
        ) : (
          <Typography variant="body2" sx={{ mb: 1, fontWeight: 600 }}>
            {t('archives.files.historyLockedSummary', {
              count: versions,
              first: formatDateShort(data?.first_seen),
              last: formatDateShort(data?.last_seen),
            })}
          </Typography>
        )}
        <UpgradePrompt
          compact
          requiredPlan="pro"
          message={t('archives.files.historyLocked')}
          feature="archive_history"
          surface="archive_file_history"
        />
        {/* A sample of the versions Pro lists, dimmed and inert: the line
            above says what is true of this path, this says what reading it
            looks like. Example archives, never this path's own. */}
        <Box
          inert
          aria-hidden="true"
          sx={{
            mt: 2,
            opacity: 0.32,
            filter: 'saturate(0.7)',
            pointerEvents: 'none',
            userSelect: 'none',
          }}
        >
          <FileHistoryPreview />
        </Box>
      </Box>
    )
  }

  return (
    <Box>
      {data && sortedEntries.length === 0 && (
        <Typography variant="body2" sx={{ color: 'text.secondary' }}>
          {fullyIndexed
            ? t('archives.files.historyEmpty')
            : t('archives.files.historyEmptyIndexed')}
        </Typography>
      )}
      {partiallyIndexed && coverage && (
        <Typography variant="caption" sx={{ color: 'text.secondary', display: 'block', mb: 1 }}>
          {t('archives.files.historyCoverage', {
            indexed: coverage.indexed,
            count: coverage.total,
          })}
        </Typography>
      )}
      <Box>
        {sortedEntries.map((entry, index) => {
          const state = peekable ? peekState(entry) : 'none'
          const previous = state === 'ok' ? (previousOf.get(entry.archive_id) ?? null) : null
          return (
            <FileHistoryEntryLine
              key={entry.archive_id}
              entry={entry}
              isFirst={entry.archive_id === firstAddedId}
              isLatest={index === 0 && hasContent(entry)}
              // A removal's archive does not hold the file: nothing to restore.
              onRestore={entry.change === 'removed' ? undefined : onRestoreEntry}
              onDownload={repository && hasContent(entry) ? download : undefined}
              onView={state === 'none' ? undefined : (e) => openPeek(e, null)}
              peekBlock={state === 'ok' || state === 'none' ? null : state}
              onCompare={
                previous && peekState(previous) === 'ok' ? (e) => openPeek(e, previous) : undefined
              }
            />
          )
        })}
      </Box>
      {repository && peek && path && (
        <FilePeekDialog
          open
          onClose={() => setPeek(null)}
          repository={repository}
          path={path}
          entry={peek.entry}
          previous={peek.previous}
          onRestore={onRestoreEntry}
        />
      )}
      {olderArchivesIndexed && notPresentOlderCount > 0 && (
        <Typography variant="caption" sx={{ color: 'text.secondary', display: 'block', mt: 1 }}>
          {t('archives.files.notPresent', { count: notPresentOlderCount })}
        </Typography>
      )}
    </Box>
  )
}

function usePathHistory(repositoryId: number, path: string | null) {
  return useQuery({
    queryKey: ['path-history', repositoryId, path],
    queryFn: () => archivesAPI.getPathHistory(repositoryId, path as string).then((res) => res.data),
    enabled: !!path,
  })
}

export default function FileHistoryPanel(props: FileHistoryPanelProps) {
  // Same query key as the content's, so the header costs no second request.
  const { data, isError, isFetching, refetch } = usePathHistory(props.repositoryId, props.path)
  // No PlanGate: the content renders the version count for every plan and
  // locks the versions themselves (spec 2026-09-21, section 1).
  return (
    <>
      {props.header && props.path && (
        <FileHistoryHeader
          path={props.path}
          repositoryName={props.header.repositoryName}
          history={data}
          failed={isError && !isFetching}
          onRetry={() => void refetch()}
        />
      )}
      <FileHistoryPanelContent {...props} />
    </>
  )
}
