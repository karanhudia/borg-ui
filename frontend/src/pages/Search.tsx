import { useEffect, useRef, useState } from 'react'
import {
  Alert,
  Box,
  Button,
  DialogContent,
  DialogTitle,
  Skeleton,
  Stack,
  Typography,
} from '@mui/material'
import { useMediaQuery, useTheme } from '@mui/material'
import { useTranslation } from 'react-i18next'
import { useQuery } from '@tanstack/react-query'
import { useNavigate, useSearchParams } from 'react-router-dom'
import PageHeader from '../components/PageHeader'
import SearchBox from '../components/shared/SearchBox'
import ResponsiveDialog from '../components/shared/ResponsiveDialog'
import UpgradePrompt from '../components/UpgradePrompt'
import FileHistoryPanel from '../components/archives/FileHistoryPanel'
import HistoryPanePrompt from '../components/archives/HistoryPanePrompt'
import RepositoryResultSection from '../components/search/RepositoryResultSection'
import SearchIndexStateNotes from '../components/search/SearchIndexStateNotes'
import SearchTeaserCounts from '../components/search/SearchTeaserCounts'
import { formatCount, resultBucket } from '../components/search/format'
import { searchAPI } from '../services/api'
import { useAnalytics } from '../hooks/useAnalytics'
import useFillViewport from '../hooks/useFillViewport'
import { usePermissions } from '../hooks/usePermissions'
import { usePlan } from '../hooks/usePlan'
import { restoreSearchHitUrl } from '../utils/restorePaths'
import type { UniversalSearchResponse } from '../types/archives'

const PER_REPO = 5
const LIST_WIDTH = 420

interface Selection {
  repositoryId: number
  repositoryName: string
  borgVersion?: number
  path: string
  /** Community: the history lists no versions to restore from, so the
   *  newest archive holding the path is offered directly. */
  newestArchiveId?: number
}

type CanRestore = (repositoryId: number) => boolean

function HistoryPane({ selection, canRestore }: { selection: Selection; canRestore: CanRestore }) {
  const { t } = useTranslation()
  const navigate = useNavigate()
  const newest = selection.newestArchiveId
  const restore = canRestore(selection.repositoryId)
    ? (archiveId: number) =>
        navigate(restoreSearchHitUrl(selection.repositoryId, archiveId, selection.path))
    : undefined
  return (
    <>
      <FileHistoryPanel
        header={{ repositoryName: selection.repositoryName }}
        repositoryId={selection.repositoryId}
        repository={{ id: selection.repositoryId, borg_version: selection.borgVersion }}
        path={selection.path}
        // The Archives page owns the restore wizard: hand the version over
        // rather than building a second restore flow here.
        onRestoreEntry={restore && ((entry) => restore(entry.archive_id))}
      />
      {/* Restore is never gated (spec 6.6), even where the history is. */}
      {restore && newest !== undefined && (
        <Button variant="outlined" size="small" sx={{ mt: 1.5 }} onClick={() => restore(newest)}>
          {t('search.restoreNewest')}
        </Button>
      )}
    </>
  )
}

function Results({
  data,
  selection,
  onSelect,
}: {
  data: UniversalSearchResponse
  selection: Selection | null
  onSelect: (selection: Selection) => void
}) {
  const { t } = useTranslation()
  const [collapsed, setCollapsed] = useState<Record<number, boolean>>({})
  const locked = data.detail_locked
  const notes = (
    <SearchIndexStateNotes
      notIndexed={data.not_indexed}
      indexing={data.indexing}
      notSearched={data.not_searched}
    />
  )

  if (data.repositories.length === 0) {
    return (
      <Box sx={{ py: 2 }}>
        <Typography variant="body1" sx={{ px: 2, fontWeight: 600 }}>
          {t('search.noMatches', { count: data.indexed_repositories })}
        </Typography>
        <Typography variant="body2" sx={{ px: 2, color: 'text.secondary' }}>
          {t('search.noMatchesTip')}
        </Typography>
        {notes}
      </Box>
    )
  }

  return (
    <>
      {locked && (
        <Stack spacing={1.5} sx={{ px: 2, py: 1.5 }}>
          <SearchTeaserCounts repositories={data.repositories} />
          <UpgradePrompt
            compact
            requiredPlan="pro"
            feature="archive_history"
            surface="universal_search"
            message={t('search.locked')}
          />
        </Stack>
      )}
      {data.repositories
        .filter((repo) => !locked || repo.results.length > 0)
        .map((repo, index) => (
          <RepositoryResultSection
            key={repo.id}
            repository={repo}
            query={data.query}
            locked={locked}
            expanded={!(collapsed[repo.id] ?? (!locked && index > 0))}
            onToggle={() =>
              setCollapsed((prev) => ({
                ...prev,
                [repo.id]: !(prev[repo.id] ?? (!locked && index > 0)),
              }))
            }
            selectedPath={selection?.repositoryId === repo.id ? selection.path : null}
            onSelect={(path) =>
              onSelect({
                repositoryId: repo.id,
                repositoryName: repo.name,
                borgVersion: repo.borg_version ?? undefined,
                path,
                newestArchiveId: locked
                  ? (repo.results.find((r) => r.path === path)?.restore_archive_id ?? undefined)
                  : undefined,
              })
            }
          />
        ))}
      {notes}
    </>
  )
}

/** Universal search (spec 2026-09-16, section 6.5): one filename search
 *  across every repository the user can view, grouped by repository, with
 *  the picked file's history and restore beside the list. */
export function SearchContent({ canRestore }: { canRestore: CanRestore }) {
  const { t } = useTranslation()
  const theme = useTheme()
  const isMobile = useMediaQuery(theme.breakpoints.down('md'))
  const [searchParams, setSearchParams] = useSearchParams()
  const q = (searchParams.get('q') ?? '').trim()
  const [draft, setDraft] = useState(q)
  const [selection, setSelection] = useState<Selection | null>(null)
  const { trackArchive, EventAction } = useAnalytics()
  const { plan } = usePlan()
  // One event per distinct term in this visit, revisits included.
  const tracked = useRef(new Set<string>())

  useEffect(() => {
    setDraft(q)
    setSelection(null)
  }, [q])

  const { data, isLoading, isError } = useQuery({
    queryKey: ['universal-search', q],
    queryFn: () => searchAPI.all(q, PER_REPO).then((res) => res.data),
    enabled: q.length > 0,
  })
  // Desktop: the two panes fill the window and scroll on their own, so the
  // picked file's history stays beside the list however far down it is.
  const frameRef = useRef<HTMLDivElement>(null)
  const frameHeight = useFillViewport(frameRef, 360, [!!data, isMobile])

  useEffect(() => {
    if (!data || tracked.current.has(data.query)) return
    tracked.current.add(data.query)
    trackArchive(EventAction.SEARCH, undefined, {
      surface: 'universal_search',
      plan,
      result_bucket: resultBucket(data.total_matches),
    })
  }, [data, plan, trackArchive, EventAction])

  const submit = (event: React.FormEvent) => {
    event.preventDefault()
    const term = draft.trim()
    if (term) setSearchParams({ q: term })
  }

  return (
    <Box>
      <PageHeader
        title={t('search.title')}
        subtitle={
          data && data.repositories.length > 0
            ? t('search.summary', {
                matches: t('search.matches', {
                  count: data.total_matches,
                  shown: formatCount(data.total_matches, data.total_capped),
                }),
                repositories: t('search.repositories', { count: data.repositories.length }),
              })
            : undefined
        }
        actions={
          <Box
            component="form"
            role="search"
            onSubmit={submit}
            sx={{ width: { xs: '100%', md: 320 } }}
          >
            <SearchBox value={draft} onChange={setDraft} placeholder={t('search.placeholder')} />
          </Box>
        }
      />
      {!q && (
        <Typography variant="body2" sx={{ color: 'text.secondary' }}>
          {t('search.hint')}
        </Typography>
      )}
      {isError && <Alert severity="error">{t('search.failed')}</Alert>}
      {q && isLoading && (
        <Box>
          {[0, 1, 2, 3].map((n) => (
            <Skeleton key={n} height={48} />
          ))}
        </Box>
      )}
      {data && (
        <Box
          ref={frameRef}
          sx={{
            height: isMobile ? undefined : frameHeight,
            display: 'flex',
            border: 1,
            borderColor: 'divider',
            borderRadius: 2,
            overflow: 'hidden',
            bgcolor: 'background.paper',
          }}
        >
          <Box
            sx={{
              width: { xs: '100%', md: LIST_WIDTH },
              flexShrink: 0,
              overflowY: { md: 'auto' },
              borderRight: { md: 1 },
              borderColor: { md: 'divider' },
            }}
          >
            <Results data={data} selection={selection} onSelect={setSelection} />
          </Box>
          {!isMobile && (
            <Box sx={{ flex: 1, minWidth: 0, overflowY: 'auto', px: 2.5, py: 2 }}>
              {selection ? (
                <HistoryPane selection={selection} canRestore={canRestore} />
              ) : (
                <HistoryPanePrompt message={t('search.selectPrompt')} />
              )}
            </Box>
          )}
        </Box>
      )}
      {isMobile && (
        <ResponsiveDialog
          open={!!selection}
          onClose={() => setSelection(null)}
          mobilePaperSx={{ height: '100dvh', maxHeight: '100dvh', borderRadius: 0 }}
        >
          <DialogTitle sx={{ pb: 1 }}>{t('search.historyTitle')}</DialogTitle>
          <DialogContent>
            {selection && <HistoryPane selection={selection} canRestore={canRestore} />}
          </DialogContent>
        </ResponsiveDialog>
      )}
    </Box>
  )
}

export default function Search() {
  const permissions = usePermissions()
  return <SearchContent canRestore={(id) => permissions.canDo(id, 'restore')} />
}
