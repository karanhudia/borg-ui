import { useState } from 'react'
import { Box, Button, ButtonBase, Chip, Collapse, List, Typography } from '@mui/material'
import ExpandMoreIcon from '@mui/icons-material/ExpandMore'
import { useTranslation } from 'react-i18next'
import { useQuery } from '@tanstack/react-query'
import SearchResultRow from '../archives/SearchResultRow'
import { archivesAPI } from '../../services/api'
import type { UniversalSearchRepository } from '../../types/archives'
import { formatCount } from './format'

// The per-repository route's own ceiling.
const SHOW_ALL_LIMIT = 200

interface RepositoryResultSectionProps {
  repository: UniversalSearchRepository
  query: string
  /** Community: the rows are a teaser, so there is nothing more to load. */
  locked: boolean
  expanded: boolean
  onToggle: () => void
  selectedPath: string | null
  onSelect: (path: string) => void
}

/** One repository's matches: a header with the count that folds the list,
 *  the first rows, and "Show all" for the rest. */
export default function RepositoryResultSection({
  repository,
  query,
  locked,
  expanded,
  onToggle,
  selectedPath,
  onSelect,
}: RepositoryResultSectionProps) {
  const { t } = useTranslation()
  const [showAll, setShowAll] = useState(false)
  const {
    data: all,
    isFetching,
    isError,
    refetch,
  } = useQuery({
    queryKey: ['archive-search', repository.id, query, SHOW_ALL_LIMIT],
    queryFn: () => archivesAPI.search(repository.id, query, SHOW_ALL_LIMIT).then((res) => res.data),
    enabled: showAll,
  })
  const rows = showAll && all ? all.results : repository.results
  const count = formatCount(repository.match_count, repository.match_count_capped)
  // Stays up until the full list is on screen, so a failed load can be
  // retried and a cached one revealed. A capped count is a lower bound.
  const more =
    !locked &&
    !(showAll && all) &&
    (repository.match_count > repository.results.length || repository.match_count_capped)
  const listId = `search-section-${repository.id}`

  return (
    <Box component="section" sx={{ borderBottom: 1, borderColor: 'divider' }}>
      <ButtonBase
        onClick={onToggle}
        aria-expanded={expanded}
        aria-controls={listId}
        sx={{
          width: '100%',
          minHeight: 48,
          px: 2,
          gap: 1,
          justifyContent: 'flex-start',
          '&:hover': { bgcolor: 'action.hover' },
        }}
      >
        <ExpandMoreIcon
          fontSize="small"
          sx={{
            color: 'text.secondary',
            transform: expanded ? 'none' : 'rotate(-90deg)',
            transition: 'transform 150ms ease-out',
          }}
        />
        <Typography variant="subtitle2" noWrap sx={{ minWidth: 0 }}>
          {repository.name}
        </Typography>
        <Chip
          size="small"
          label={count}
          aria-label={t('search.matches', { count: repository.match_count, shown: count })}
        />
      </ButtonBase>
      <Collapse in={expanded} unmountOnExit>
        <List id={listId} disablePadding>
          {rows.map((result) => (
            <SearchResultRow
              key={result.path}
              result={result}
              present={result.present_in_latest !== false}
              selected={result.path === selectedPath}
              onSelect={() => onSelect(result.path)}
            />
          ))}
        </List>
        {more && (
          <Box sx={{ px: 2, py: 1, display: 'flex', alignItems: 'center', gap: 1 }}>
            {isError && !isFetching && (
              <Typography variant="caption" role="status" sx={{ color: 'error.main' }}>
                {t('search.showAllFailed')}
              </Typography>
            )}
            <Button
              size="small"
              onClick={() => (showAll ? refetch() : setShowAll(true))}
              disabled={isFetching}
            >
              {isError ? t('search.showAllRetry') : t('search.showAll', { count })}
            </Button>
          </Box>
        )}
        {showAll && all?.truncated && (
          <Typography
            variant="caption"
            sx={{ display: 'block', px: 2, py: 1, color: 'text.secondary' }}
          >
            {t('search.showAllTruncated', { count: all.results.length })}
          </Typography>
        )}
      </Collapse>
    </Box>
  )
}
