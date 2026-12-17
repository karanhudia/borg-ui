import { Alert, Box, Button, Chip, Stack, Tooltip, Typography } from '@mui/material'
import { useTranslation } from 'react-i18next'
import { LifeBuoy, ShieldAlert, ShieldCheck, ShieldOff, ShieldX } from 'lucide-react'
import DataTable, { Column } from './DataTable'
import RepositoryCell from './RepositoryCell'
import StatusBadge from './StatusBadge'
import RestoreCheckRanOn, { RestoreCheckRanOnValue } from './RestoreCheckRanOn'
import { formatCronHuman, formatDateCompact } from '../utils/dateUtils'

export type CoverageStatus = 'verified' | 'failing' | 'stale' | 'never_verified'

export interface RestoreCheckCoverageRow {
  repository_id: number
  repository_name: string
  repository_path: string
  status: CoverageStatus
  schedule: {
    cron_expression: string
    timezone: string
    enabled: boolean
    mode: 'canary' | 'probe_paths' | 'full_archive'
  } | null
  next_run: string | null
  last_verdict: {
    status: string
    completed_at: string | null
    operation_id: number
    ran_on?: RestoreCheckRanOnValue
    agent?: string | null
  } | null
  last_passed_at: string | null
  passed_30d: number
  failed_30d: number
}

export interface RestoreCheckCoverageData {
  generated_at: string
  window_days: number
  window_start: string
  retention_days: number
  retention_shorter_than_window: boolean
  summary: Record<CoverageStatus | 'total', number>
  repositories: RestoreCheckCoverageRow[]
}

const STATUS_STYLE = {
  verified: { color: 'success', icon: ShieldCheck },
  failing: { color: 'error', icon: ShieldX },
  stale: { color: 'warning', icon: ShieldAlert },
  never_verified: { color: 'default', icon: ShieldOff },
} as const

const MODE_KEY = {
  canary: 'scheduledRestoreChecks.modes.canary',
  probe_paths: 'scheduledRestoreChecks.modes.probePaths',
  full_archive: 'scheduledRestoreChecks.modes.fullArchive',
} as const

function CoverageStatusChip({ status }: { status: CoverageStatus }) {
  const { t } = useTranslation()
  const { color, icon: Icon } = STATUS_STYLE[status]
  return (
    <Chip
      size="small"
      variant="outlined"
      color={color}
      icon={<Icon size={14} />}
      label={t(`restoreCheckCoverage.status.${status}`)}
    />
  )
}

interface RestoreCheckCoverageProps {
  data?: RestoreCheckCoverageData
  loading?: boolean
  /** The request failed: shown instead of the empty state, with a retry. */
  error?: boolean
  onRetry?: () => void
}

export default function RestoreCheckCoverage({
  data,
  loading = false,
  error = false,
  onRetry,
}: RestoreCheckCoverageProps) {
  const { t } = useTranslation()
  const rows = data?.repositories ?? []
  const summary = data?.summary

  const columns: Column<RestoreCheckCoverageRow>[] = [
    {
      id: 'repository',
      label: t('integrity.history.columns.repository'),
      width: '28%',
      minWidth: '220px',
      mobileFullWidth: true,
      render: (row) => (
        <RepositoryCell
          repositoryName={row.repository_name}
          repositoryPath={row.repository_path}
          withIcon={false}
        />
      ),
    },
    {
      id: 'status',
      label: t('common.status'),
      width: '150px',
      render: (row) => <CoverageStatusChip status={row.status} />,
    },
    {
      id: 'schedule',
      label: t('common.schedule'),
      width: '22%',
      minWidth: '180px',
      render: (row) => {
        if (!row.schedule) {
          return (
            <Typography variant="body2" sx={{ color: 'text.secondary' }}>
              {t('restoreCheckCoverage.notScheduled')}
            </Typography>
          )
        }
        return (
          <Tooltip title={`${row.schedule.cron_expression} (${row.schedule.timezone})`} arrow>
            <Box sx={{ minWidth: 0 }}>
              <Typography variant="body2" noWrap>
                {row.schedule.enabled
                  ? formatCronHuman(row.schedule.cron_expression)
                  : t('restoreCheckCoverage.paused')}
              </Typography>
              <Typography variant="caption" noWrap sx={{ color: 'text.secondary' }}>
                {t(MODE_KEY[row.schedule.mode])}
              </Typography>
            </Box>
          </Tooltip>
        )
      },
    },
    {
      id: 'last_verdict',
      label: t('restoreCheckCoverage.columns.lastVerdict'),
      width: '230px',
      render: (row) =>
        row.last_verdict ? (
          <Stack spacing={0.5} sx={{ alignItems: 'flex-start' }}>
            <StatusBadge
              status={row.last_verdict.status}
              tooltip={
                row.last_passed_at
                  ? t('restoreCheckCoverage.lastPassed', {
                      date: formatDateCompact(row.last_passed_at),
                    })
                  : t('restoreCheckCoverage.neverPassed')
              }
            />
            <Typography variant="caption" sx={{ color: 'text.secondary' }}>
              {formatDateCompact(row.last_verdict.completed_at)}
            </Typography>
            <RestoreCheckRanOn ranOn={row.last_verdict.ran_on} agent={row.last_verdict.agent} />
          </Stack>
        ) : (
          <Typography variant="body2" sx={{ color: 'text.secondary' }}>
            {row.last_passed_at
              ? t('restoreCheckCoverage.lastPassed', {
                  date: formatDateCompact(row.last_passed_at),
                })
              : t('common.never')}
          </Typography>
        ),
    },
    {
      id: 'next_run',
      label: t('scheduledRestoreChecks.stats.nextCheck'),
      width: '150px',
      render: (row) => (
        <Typography variant="body2">
          {row.next_run ? formatDateCompact(row.next_run) : t('common.na')}
        </Typography>
      ),
    },
    {
      id: 'window',
      label: t('restoreCheckCoverage.columns.window', { days: data?.window_days ?? 30 }),
      width: '170px',
      render: (row) => (
        <Typography variant="body2" sx={{ fontVariantNumeric: 'tabular-nums' }}>
          {t('restoreCheckCoverage.counts', { passed: row.passed_30d, failed: row.failed_30d })}
        </Typography>
      ),
    },
  ]

  return (
    <Box>
      <Typography variant="h6" sx={{ fontWeight: 600 }}>
        {t('restoreCheckCoverage.title')}
      </Typography>
      <Typography variant="body2" sx={{ color: 'text.secondary', mb: 1.5 }}>
        {t('restoreCheckCoverage.description')}
      </Typography>

      {summary && summary.total > 0 && (
        <Stack
          direction="row"
          spacing={1}
          useFlexGap
          sx={{ flexWrap: 'wrap', alignItems: 'center', mb: 1.5 }}
        >
          <Typography variant="body2" sx={{ fontWeight: 600, mr: 0.5 }}>
            {t('restoreCheckCoverage.summary', {
              verified: summary.verified,
              total: summary.total,
              days: data.window_days,
            })}
          </Typography>
          {(['failing', 'stale', 'never_verified'] as const)
            .filter((status) => summary[status] > 0)
            .map((status) => {
              const { color, icon: Icon } = STATUS_STYLE[status]
              return (
                <Chip
                  key={status}
                  size="small"
                  color={color}
                  variant="outlined"
                  icon={<Icon size={14} />}
                  label={t(`restoreCheckCoverage.summaryChip.${status}`, {
                    count: summary[status],
                  })}
                />
              )
            })}
        </Stack>
      )}

      {data?.retention_shorter_than_window && (
        <Alert severity="info" sx={{ mb: 1.5 }}>
          {t('restoreCheckCoverage.retentionNote', {
            retention: data.retention_days,
            days: data.window_days,
          })}
        </Alert>
      )}

      {error && (
        <Alert
          severity={data ? 'warning' : 'error'}
          sx={{ mb: data ? 1.5 : 0 }}
          action={
            onRetry && (
              <Button color="inherit" size="small" onClick={onRetry}>
                {t('restoreCheckCoverage.retry')}
              </Button>
            )
          }
        >
          {t(data ? 'restoreCheckCoverage.refreshFailed' : 'restoreCheckCoverage.loadFailed')}
        </Alert>
      )}

      {!(error && !data) && (
        <DataTable
          data={rows}
          columns={columns}
          getRowKey={(row) => row.repository_id}
          loading={loading}
          tableId="schedule-restore-coverage"
          emptyState={{
            icon: <LifeBuoy size={28} />,
            title: t('restoreCheckCoverage.emptyTitle'),
            description: t('restoreCheckCoverage.emptyDescription'),
          }}
        />
      )}
    </Box>
  )
}
