import { Box, ButtonBase, Tooltip, Typography } from '@mui/material'
import { useTranslation } from 'react-i18next'
import { Link as RouterLink } from 'react-router-dom'
import { formatBytes, formatDateTimeFull } from '../../utils/dateUtils'
import { useT } from './tokens'
import type { ThisMachineSnapshot } from './useThisMachine'

const HEIGHT = 44
const MIN_BAR = 3
const MAX_BAR_WIDTH = 14

/** One bar per snapshot, oldest first; height is how much changed. */
export function ThisMachineTimeline({
  snapshots,
  browseHref,
}: {
  snapshots: ThisMachineSnapshot[]
  browseHref: (archiveId: number) => string
}) {
  const T = useT()
  const { t } = useTranslation()
  if (snapshots.length === 0) {
    return (
      <Typography sx={{ fontSize: '0.75rem', color: T.textMuted }}>
        {t('dashboard.thisMachine.timelineEmpty')}
      </Typography>
    )
  }
  // Square root keeps one huge snapshot from flattening every other bar.
  const scale = Math.sqrt(Math.max(...snapshots.map((s) => s.changed_bytes ?? 0), 1))
  return (
    <Box>
      <Box
        sx={{
          display: 'flex',
          justifyContent: 'space-between',
          gap: 1,
          flexWrap: 'wrap',
          mb: 0.5,
        }}
      >
        <Typography sx={{ fontSize: '0.6875rem', fontWeight: 500, color: T.textMuted }}>
          {t('dashboard.thisMachine.timelineCount', { count: snapshots.length })}
        </Typography>
        {/* Visible on touch screens too, where there is no hover. */}
        <Typography sx={{ fontSize: '0.6875rem', color: T.textMuted }}>
          {t('dashboard.thisMachine.timelineHint')}
        </Typography>
      </Box>
      <Box
        role="group"
        aria-label={t('dashboard.thisMachine.timelineLabel')}
        sx={{ display: 'flex', alignItems: 'flex-end', gap: '2px', height: HEIGHT }}
      >
        {snapshots.map((snapshot) => {
          const date = formatDateTimeFull(snapshot.created_at)
          const label =
            snapshot.changed_bytes == null
              ? t('dashboard.thisMachine.snapshotBarUnknown', { date })
              : t('dashboard.thisMachine.snapshotBar', {
                  date,
                  size: formatBytes(snapshot.changed_bytes),
                })
          const ratio = Math.sqrt(snapshot.changed_bytes ?? 0) / scale
          return (
            <Tooltip key={snapshot.archive_id} title={label} placement="top" arrow>
              <ButtonBase
                component={RouterLink}
                to={browseHref(snapshot.archive_id)}
                aria-label={label}
                sx={{
                  flex: '1 1 0',
                  minWidth: 0,
                  // A few snapshots stay bars, not one wide block.
                  maxWidth: MAX_BAR_WIDTH,
                  height: '100%',
                  display: 'flex',
                  alignItems: 'flex-end',
                  borderRadius: '3px',
                  '&:hover > span, &.Mui-focusVisible > span': { bgcolor: T.green, opacity: 1 },
                  '&.Mui-focusVisible': { outline: `2px solid ${T.green}`, outlineOffset: 1 },
                }}
              >
                <Box
                  component="span"
                  sx={{
                    display: 'block',
                    width: '100%',
                    height: Math.max(MIN_BAR, Math.round(ratio * HEIGHT)),
                    borderRadius: '2px',
                    bgcolor: T.textDim,
                    opacity: 0.55,
                    transition: 'background-color 150ms ease-out',
                    '@media (prefers-reduced-motion: reduce)': { transition: 'none' },
                  }}
                />
              </ButtonBase>
            </Tooltip>
          )
        })}
      </Box>
    </Box>
  )
}
