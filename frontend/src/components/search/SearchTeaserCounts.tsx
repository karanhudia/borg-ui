import { Chip, Stack } from '@mui/material'
import type { UniversalSearchRepository } from '../../types/archives'
import { formatCount } from './format'

/** Community: how many matches each repository holds. The counts make the
 *  case for the full list; the three rows above them are the feature. */
export default function SearchTeaserCounts({
  repositories,
}: {
  repositories: UniversalSearchRepository[]
}) {
  return (
    <Stack direction="row" sx={{ flexWrap: 'wrap', gap: 1 }}>
      {repositories.map((repo) => (
        <Chip
          key={repo.id}
          size="small"
          variant="outlined"
          label={`${repo.name} · ${formatCount(repo.match_count, repo.match_count_capped)}`}
        />
      ))}
    </Stack>
  )
}
