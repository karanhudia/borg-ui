import { Stack, Typography } from '@mui/material'
import { useTranslation } from 'react-i18next'
import type { RepositoryRef } from '../../types/archives'

interface SearchIndexStateNotesProps {
  notIndexed: RepositoryRef[]
  indexing: RepositoryRef[]
  notSearched: RepositoryRef[]
}

/** The repositories a search could not see, and why, so a missing match
 *  never reads as "the file is not there". */
export default function SearchIndexStateNotes({
  notIndexed,
  indexing,
  notSearched,
}: SearchIndexStateNotesProps) {
  const { t } = useTranslation()
  const lines = [
    { key: 'notSearched', repos: notSearched },
    { key: 'notIndexed', repos: notIndexed },
    { key: 'indexing', repos: indexing },
  ].filter((line) => line.repos.length > 0)
  if (lines.length === 0) return null

  return (
    <Stack spacing={0.75} sx={{ px: 2, py: 1.5 }}>
      {lines.map(({ key, repos }) => (
        <Typography key={key} variant="body2" sx={{ color: 'text.secondary' }}>
          {t(`search.state.${key}`, {
            count: repos.length,
            names: repos.map((r) => r.name).join(', '),
          })}
        </Typography>
      ))}
    </Stack>
  )
}
