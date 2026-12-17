import { Stack, Tooltip, Typography } from '@mui/material'
import { useTranslation } from 'react-i18next'
import { CircleHelp, Laptop, Server } from 'lucide-react'

export type RestoreCheckRanOnValue = 'host' | 'agent' | 'unknown'

const ICONS = { host: Server, agent: Laptop, unknown: CircleHelp } as const

interface RestoreCheckRanOnProps {
  ranOn?: RestoreCheckRanOnValue | null
  agent?: string | null
}

/** Where a restore check ran: the Borg UI host, an agent, or not recorded. */
export default function RestoreCheckRanOn({ ranOn, agent }: RestoreCheckRanOnProps) {
  const { t } = useTranslation()
  const place = ranOn ?? 'unknown'
  const Icon = ICONS[place]
  const label =
    place === 'agent'
      ? agent
        ? t('restoreCheckCoverage.ranOn.agent', { name: agent })
        : t('restoreCheckCoverage.ranOn.agentUnnamed')
      : t(`restoreCheckCoverage.ranOn.${place}`)
  const hint = place === 'unknown' ? t('restoreCheckCoverage.ranOn.unknownHint') : label

  return (
    <Tooltip title={hint} arrow>
      <Stack
        direction="row"
        spacing={0.5}
        sx={{ alignItems: 'center', minWidth: 0, color: 'text.secondary' }}
      >
        <Icon size={14} aria-hidden style={{ flexShrink: 0 }} />
        <Typography variant="caption" noWrap sx={{ minWidth: 0 }}>
          {label}
        </Typography>
      </Stack>
    </Tooltip>
  )
}
