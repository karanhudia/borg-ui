import { Box, Chip, ListItemButton, Tooltip, Typography } from '@mui/material'
import { useTranslation } from 'react-i18next'
import FileTypeIcon from '../FileTypeIcon'
import { splitPath } from './pathParts'
import { parseBackendDate } from '../../utils/dateUtils'
import type { SearchResult } from '../../types/archives'

interface SearchResultRowProps {
  result: SearchResult
  /** Whether the file is still in the newest archive of its series. */
  present: boolean
  selected: boolean
  onSelect: () => void
}

/** One file a search found: name, folder, when it was last seen and in how
 *  many archives, and whether it is still there. Shared by the
 *  per-repository search dialog and the universal search page. */
export default function SearchResultRow({
  result,
  present,
  selected,
  onSelect,
}: SearchResultRowProps) {
  const { t } = useTranslation()
  const { dir, name } = splitPath(result.path)

  return (
    <ListItemButton
      selected={selected}
      onClick={onSelect}
      data-testid={`search-result-${result.path}`}
      sx={{ alignItems: 'flex-start', gap: 1.25, py: 1.25 }}
    >
      <Box sx={{ pt: 0.25, flexShrink: 0 }}>
        <FileTypeIcon name={name} type="file" size={18} />
      </Box>
      <Box sx={{ minWidth: 0, flex: 1 }}>
        <Typography variant="body2" noWrap sx={{ fontWeight: 600 }}>
          {name}
        </Typography>
        <Tooltip title={result.path} enterDelay={700} placement="top-start">
          {/* The deepest folders identify the file, so the directory is cut at
              the front: "local/Users/…/Documents/taxes/" beats a row that
              ellipsises away everything after the home directory. The path sits
              in an isolated ltr run so rtl does not reorder leading "_" or
              digits to the end. */}
          <Typography
            variant="caption"
            noWrap
            sx={{
              display: 'block',
              direction: 'rtl',
              textAlign: 'left',
              color: 'text.secondary',
              fontFamily: 'ui-monospace, SFMono-Regular, Menlo, monospace',
            }}
          >
            <bdi dir="ltr">{dir.replace(/\/$/, '')}</bdi>
          </Typography>
        </Tooltip>
        <Typography variant="caption" sx={{ color: 'text.secondary', display: 'block' }}>
          {t('archives.search.lastSeen', {
            date: parseBackendDate(result.last_seen).toLocaleDateString(),
          })}
          {' · '}
          {t('archives.search.inArchives', { count: result.archive_count })}
        </Typography>
      </Box>
      <Chip
        size="small"
        variant="outlined"
        color={present ? 'success' : 'default'}
        label={present ? t('archives.search.present') : t('archives.search.absent')}
        sx={{ flexShrink: 0, mt: 0.25 }}
      />
    </ListItemButton>
  )
}
