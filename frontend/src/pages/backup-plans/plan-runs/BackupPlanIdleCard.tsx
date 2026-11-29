import {
  alpha,
  Box,
  Button,
  Chip,
  CircularProgress,
  IconButton,
  Switch,
  Tooltip,
  Typography,
  useTheme,
} from '@mui/material'
import {
  CalendarClock,
  Database,
  Folder,
  History,
  Pause,
  Play,
  SquarePen,
  Trash2,
} from 'lucide-react'
import type { KeyboardEvent } from 'react'
import type { TFunction } from 'i18next'

import BackupPlanScheduleBadge from '../../../components/BackupPlanScheduleBadge'
import { formatRelativeTime, formatTimeRange } from '../../../utils/dateUtils'
import type { BackupPlan, BackupPlanRun } from '../../../types'
import { isActiveRun } from '../runStatus'
import { RunStatusLeadIcon } from './RunStatusLeadIcon'
import { runStatusIconColor } from './runStatusIconColor'
import { SystemChip } from '../../../components/shared/SystemChip'

// Brand emerald, matches the LIVE_DOT in ActiveBackupPlanRunCard. Carries the
// "this plan is running" signal back to the idle card without re-tinting the
// surface.
const LIVE_DOT = '#059669'

const PLAN_STAT_COLORS = ['primary', 'success', 'warning', 'info'] as const

interface BackupPlanIdleCardProps {
  plan: BackupPlan
  latestRun: BackupPlanRun | undefined
  isHighlighted: boolean
  planUsesProFeatures: boolean
  planBlockedByLicense: boolean
  planIsStarting: boolean
  runDisabled: boolean
  runTooltip: string
  sourceTypeLabel: string
  hasRunHistory: boolean
  onRun: () => void
  /** Run is locked by the plan: a click opens the upgrade card instead. */
  onLockedRun?: () => void
  onToggle: () => void
  onEdit: () => void
  onDelete: () => void
  /** The delete is out (#1197): the delete action is disabled and shows it. */
  planIsDeleting?: boolean
  onViewHistory: () => void
  onViewRepositories: () => void
  onToggleRepository: (repositoryId: number) => void
  togglingRepositoryId: number | null
  planIsToggling: boolean
  t: TFunction
  formatStatusLabel: (status?: string) => string
}

export function BackupPlanIdleCard({
  plan,
  latestRun,
  isHighlighted,
  planUsesProFeatures,
  planBlockedByLicense,
  planIsStarting,
  runDisabled,
  runTooltip,
  sourceTypeLabel,
  hasRunHistory,
  onRun,
  onLockedRun,
  onToggle,
  onEdit,
  onDelete,
  planIsDeleting = false,
  onViewHistory,
  onViewRepositories,
  onToggleRepository,
  togglingRepositoryId,
  planIsToggling,
  t,
  formatStatusLabel,
}: BackupPlanIdleCardProps) {
  const theme = useTheme()
  const isDark = theme.palette.mode === 'dark'

  const ACCENT_IDLE = theme.palette.success.main
  const ACCENT_HIGHLIGHT = theme.palette.primary.main

  const planIsRunning = isActiveRun(latestRun?.status)

  const iconBtnSx = {
    width: 32,
    height: 32,
    borderRadius: 1.5,
    color: 'text.secondary',
    '&:hover': {
      bgcolor: isDark ? alpha('#fff', 0.07) : alpha('#000', 0.06),
      color: 'text.primary',
    },
    '&.Mui-disabled': { opacity: 0.28 },
  }

  const coloredIconBtnSx = (colorKey: 'primary' | 'success' | 'secondary' | 'warning' | 'info') => {
    const color = (theme.palette[colorKey] as { main: string }).main
    return {
      ...iconBtnSx,
      color: alpha(color, 0.75),
      '&:hover': {
        bgcolor: alpha(color, isDark ? 0.12 : 0.09),
        color,
      },
      '&.Mui-disabled': { opacity: 0.28 },
    }
  }

  const lastRunStartedAt = latestRun?.started_at || latestRun?.created_at
  const lastRunValue = lastRunStartedAt ? formatRelativeTime(lastRunStartedAt) : t('common.never')
  const lastRunTooltip = lastRunStartedAt
    ? `${formatStatusLabel(latestRun?.status)} · ${formatTimeRange(
        latestRun?.started_at ?? null,
        latestRun?.completed_at ?? null,
        latestRun?.status
      )}`
    : ''

  const scheduledValue = plan.schedule_enabled
    ? plan.next_run
      ? formatRelativeTime(plan.next_run)
      : t('backupPlans.status.scheduledBadge', { defaultValue: 'Scheduled' })
    : t('backupPlans.status.manualOnly')

  // Links the plan keeps but skips at run time (issue #879). The list payload
  // always carries `repositories`, so this needs no extra fetch.
  const skippedLinks = (plan.repositories || []).filter((link) => !link.enabled)
  const totalRepositoryCount = plan.repository_count + skippedLinks.length
  const skippedNames = skippedLinks
    .map((link) => link.repository?.name)
    .filter((name): name is string => Boolean(name))

  const keyStats = [
    {
      label: t('backupPlans.wizard.review.sources'),
      value: t('backupPlans.status.sourcePathCount', {
        count: plan.source_directories.length,
      }),
      icon: <Folder size={11} />,
      tooltip: '',
    },
    {
      label: t('backupPlans.wizard.review.repositories'),
      value:
        skippedLinks.length > 0
          ? t('backupPlans.status.repositoryCountPartial', {
              enabled: plan.repository_count,
              total: totalRepositoryCount,
            })
          : t('backupPlans.status.repositoryCount', {
              count: plan.repository_count,
            }),
      icon: <Database size={11} />,
      valueColor: skippedLinks.length > 0 ? theme.palette.warning.main : undefined,
      tooltip:
        skippedLinks.length > 0
          ? t('backupPlans.status.skippedRepositoriesTooltip', {
              names: skippedNames.join(', '),
            })
          : '',
    },
    {
      label: t('backupPlans.status.lastRunLabel', { defaultValue: 'Last run' }),
      value: lastRunValue,
      icon: latestRun ? <RunStatusLeadIcon status={latestRun.status} /> : <History size={11} />,
      iconColor: latestRun ? runStatusIconColor(latestRun.status) : undefined,
      tooltip: lastRunTooltip,
    },
    {
      label: t('backupPlans.status.nextRunLabel', { defaultValue: 'Next run' }),
      value: scheduledValue,
      icon: <CalendarClock size={11} />,
      tooltip: plan.schedule_enabled && plan.cron_expression ? plan.cron_expression : '',
    },
  ]

  const metaItems: Array<{ label: string; value: string }> = [
    { label: t('backupPlans.wizard.review.sourceLocation'), value: sourceTypeLabel },
  ]
  if (plan.repository_count > 1) {
    metaItems.push({
      label: t('backupPlans.wizard.review.runMode'),
      value:
        plan.repository_run_mode === 'parallel'
          ? t('backupPlans.status.parallel')
          : t('backupPlans.status.series'),
    })
  }
  metaItems.push({
    label: t('backupPlans.wizard.review.compression'),
    value: plan.compression,
  })

  return (
    <Box
      id={`backup-plan-${plan.id}`}
      sx={{
        position: 'relative',
        borderRadius: 2,
        bgcolor: 'background.paper',
        overflow: 'hidden',
        maxWidth: '100%',
        minWidth: 0,
        opacity: plan.enabled ? 1 : 0.65,
        boxShadow: isHighlighted
          ? `0 0 0 1px ${alpha(ACCENT_HIGHLIGHT, 0.6)}, 0 4px 16px ${alpha('#000', 0.2)}, 0 2px 8px ${alpha(ACCENT_HIGHLIGHT, 0.18)}`
          : isDark
            ? `0 0 0 1px ${alpha('#fff', 0.08)}, 0 4px 16px ${alpha('#000', 0.25)}`
            : `0 0 0 1px ${alpha('#000', 0.08)}, 0 2px 8px ${alpha('#000', 0.07)}`,
        transition: 'all 200ms cubic-bezier(0.16,1,0.3,1)',
        '&:hover': {
          transform: 'translateY(-2px)',
          boxShadow: isDark
            ? `0 0 0 1px ${alpha(ACCENT_IDLE, 0.4)}, 0 8px 24px ${alpha('#000', 0.3)}, 0 2px 8px ${alpha(ACCENT_IDLE, 0.1)}`
            : `0 0 0 1px ${alpha(ACCENT_IDLE, 0.3)}, 0 8px 24px ${alpha('#000', 0.12)}, 0 2px 8px ${alpha(ACCENT_IDLE, 0.08)}`,
        },
      }}
    >
      <Box sx={{ px: { xs: 1.75, sm: 2 }, pt: { xs: 1.75, sm: 2 }, pb: { xs: 1.5, sm: 1.75 } }}>
        <Box sx={{ mb: 1.5 }}>
          <Box
            sx={{
              display: 'flex',
              alignItems: 'center',
              justifyContent: 'space-between',
              gap: 1,
              mb: plan.description ? 0.4 : 0,
            }}
          >
            <Box sx={{ minWidth: 0, flex: 1 }}>
              <Box sx={{ display: 'flex', alignItems: 'center', gap: 0.75, flexWrap: 'wrap' }}>
                <Typography
                  variant="subtitle1"
                  noWrap
                  sx={{
                    fontWeight: 700,
                    lineHeight: 1.3,
                  }}
                >
                  {plan.name}
                </Typography>
                <SystemChip systemRole={plan.system_role} />
                {planIsRunning && (
                  <Chip
                    size="small"
                    icon={
                      <Box
                        component="span"
                        sx={{
                          width: 7,
                          height: 7,
                          borderRadius: '50%',
                          bgcolor: LIVE_DOT,
                          ml: '6px !important',
                          animation: 'idleCardLiveDot 2s ease-in-out infinite',
                          '@keyframes idleCardLiveDot': {
                            '0%, 100%': { opacity: 1, transform: 'scale(1)' },
                            '50%': { opacity: 0.45, transform: 'scale(0.82)' },
                          },
                          '@media (prefers-reduced-motion: reduce)': {
                            animation: 'none',
                          },
                        }}
                      />
                    }
                    label={t('backupPlans.status.runningNow')}
                    sx={{
                      height: 20,
                      fontSize: '0.65rem',
                      fontWeight: 600,
                      bgcolor: alpha(LIVE_DOT, isDark ? 0.18 : 0.1),
                      color: isDark ? alpha(LIVE_DOT, 0.95) : '#065f46',
                      border: `1px solid ${alpha(LIVE_DOT, isDark ? 0.4 : 0.28)}`,
                      '& .MuiChip-label': { px: 0.75 },
                    }}
                  />
                )}
                {planUsesProFeatures && (
                  <Chip
                    size="small"
                    color={planBlockedByLicense ? 'warning' : 'primary'}
                    variant={planBlockedByLicense ? 'filled' : 'outlined'}
                    label={
                      planBlockedByLicense
                        ? t('backupPlans.status.proRequired')
                        : t('backupPlans.status.pro')
                    }
                    sx={{
                      height: 18,
                      fontSize: '0.65rem',
                      '& .MuiChip-label': { px: 0.75 },
                    }}
                  />
                )}
                {isHighlighted && (
                  <Chip
                    size="small"
                    label={t('backupPlans.status.created')}
                    color="primary"
                    sx={{
                      height: 18,
                      fontSize: '0.65rem',
                      '& .MuiChip-label': { px: 0.75 },
                    }}
                  />
                )}
              </Box>
            </Box>

            <Box
              sx={{
                display: 'flex',
                alignItems: 'center',
                justifyContent: 'flex-end',
                gap: 0.75,
                flexShrink: 0,
              }}
            >
              <BackupPlanScheduleBadge
                scheduleEnabled={plan.schedule_enabled}
                nextRun={plan.next_run}
                cronExpression={plan.cron_expression}
                timezone={plan.timezone}
              />
              <Tooltip title={t('backupPlans.actions.edit')} arrow placement="left">
                <IconButton
                  size="small"
                  onClick={onEdit}
                  aria-label={t('backupPlans.actions.edit')}
                  sx={{
                    width: 28,
                    height: 28,
                    borderRadius: 1,
                    flexShrink: 0,
                    color: 'text.disabled',
                    '&:hover': {
                      color: 'text.primary',
                      bgcolor: isDark ? alpha('#fff', 0.07) : alpha('#000', 0.06),
                    },
                  }}
                >
                  <SquarePen size={14} />
                </IconButton>
              </Tooltip>
            </Box>
          </Box>

          {plan.description && (
            <Typography
              variant="body2"
              sx={{
                fontSize: '0.7rem',
                color: 'text.disabled',
                overflow: 'hidden',
                textOverflow: 'ellipsis',
                whiteSpace: 'nowrap',
              }}
              title={plan.description}
            >
              {plan.description}
            </Typography>
          )}
        </Box>

        <Box
          sx={{
            display: 'grid',
            gridTemplateColumns: { xs: 'repeat(2, 1fr)', sm: 'repeat(4, 1fr)' },
            borderRadius: 1.5,
            border: '1px solid',
            borderColor: isDark ? alpha('#fff', 0.06) : alpha('#000', 0.07),
            overflow: 'hidden',
            mb: 1.5,
            bgcolor: isDark ? alpha('#fff', 0.025) : alpha('#000', 0.018),
          }}
        >
          {keyStats.map((stat, i) => {
            const isRightColXs = i % 2 === 1
            const isLastSm = i === keyStats.length - 1
            const isFirstRowXs = i < 2
            const colorKey = PLAN_STAT_COLORS[i]
            const statColor = (theme.palette[colorKey] as { main: string }).main
            const iconColor = stat.iconColor || alpha(statColor, 0.7)
            return (
              <Tooltip key={stat.label} title={stat.tooltip} arrow>
                <Box
                  sx={{
                    px: 1.5,
                    py: 1.1,
                    cursor: stat.tooltip ? 'help' : 'default',
                    borderRight: isLastSm ? 0 : '1px solid',
                    borderBottom: { xs: isFirstRowXs ? '1px solid' : 0, sm: 0 },
                    borderColor: isDark ? alpha('#fff', 0.06) : alpha('#000', 0.07),
                    ...(isRightColXs && {
                      borderRight: { xs: 0, sm: isLastSm ? 0 : '1px solid' },
                    }),
                  }}
                >
                  <Box sx={{ display: 'flex', alignItems: 'center', gap: 0.5, mb: 0.35 }}>
                    <Box
                      sx={{
                        color: iconColor,
                        display: 'flex',
                        alignItems: 'center',
                      }}
                    >
                      {stat.icon}
                    </Box>
                    <Typography
                      sx={{
                        fontSize: '0.58rem',
                        fontWeight: 700,
                        textTransform: 'uppercase',
                        letterSpacing: '0.07em',
                        color: statColor,
                        lineHeight: 1,
                      }}
                    >
                      {stat.label}
                    </Typography>
                  </Box>
                  <Typography
                    variant="body2"
                    noWrap
                    sx={{
                      fontWeight: 600,
                      fontVariantNumeric: 'tabular-nums',
                      fontSize: '0.85rem',
                      color: stat.valueColor,
                    }}
                  >
                    {stat.value}
                  </Typography>
                </Box>
              </Tooltip>
            )
          })}
        </Box>

        {skippedLinks.length > 0 && (
          <Box
            sx={{
              display: 'flex',
              alignItems: 'center',
              flexWrap: 'wrap',
              gap: 0.75,
              mb: 1.5,
              px: 0.25,
            }}
          >
            <Typography
              sx={{
                fontSize: '0.58rem',
                fontWeight: 700,
                textTransform: 'uppercase',
                letterSpacing: '0.07em',
                color: alpha(theme.palette.warning.main, 0.85),
                lineHeight: 1,
              }}
            >
              {t('backupPlans.status.skippedLabel')}
            </Typography>
            {skippedLinks.map((link) => {
              const name =
                link.repository?.name ||
                t('backupPlans.status.repositoryFallback', { id: link.repository_id })
              return (
                <Tooltip
                  key={link.repository_id}
                  title={t('backupPlans.status.clickToResumeRepository', { name })}
                  arrow
                >
                  <Chip
                    size="small"
                    icon={<Pause size={11} />}
                    label={name}
                    onClick={() => onToggleRepository(link.repository_id)}
                    disabled={togglingRepositoryId === link.repository_id}
                    sx={{
                      height: 22,
                      fontSize: '0.68rem',
                      fontWeight: 600,
                      color: isDark ? theme.palette.warning.light : theme.palette.warning.dark,
                      bgcolor: alpha(theme.palette.warning.main, isDark ? 0.14 : 0.08),
                      border: `1px dashed ${alpha(theme.palette.warning.main, isDark ? 0.5 : 0.4)}`,
                      '& .MuiChip-icon': { color: 'inherit', ml: '6px' },
                      '& .MuiChip-label': { px: 0.75 },
                      '&:hover': {
                        bgcolor: alpha(theme.palette.warning.main, isDark ? 0.24 : 0.16),
                        borderStyle: 'solid',
                      },
                    }}
                  />
                </Tooltip>
              )
            })}
          </Box>
        )}

        <Box
          sx={{
            display: 'flex',
            gap: { xs: 1.25, sm: 1.75 },
            flexWrap: 'wrap',
            mb: 1.5,
            px: 0.25,
          }}
        >
          {metaItems.map((m) => (
            <Box
              key={m.label}
              sx={{
                display: 'flex',
                alignItems: 'center',
                gap: 0.4,
              }}
            >
              <Typography sx={{ fontSize: '0.68rem', color: 'text.disabled', lineHeight: 1 }}>
                {m.label}:
              </Typography>
              <Typography
                sx={{
                  fontSize: '0.68rem',
                  fontWeight: 600,
                  color: 'text.secondary',
                  lineHeight: 1,
                }}
              >
                {m.value}
              </Typography>
            </Box>
          ))}
        </Box>

        <Box
          sx={{
            display: 'flex',
            alignItems: 'center',
            gap: 0.5,
            pt: 1.25,
            borderTop: '1px solid',
            borderColor: isDark ? alpha('#fff', 0.06) : alpha('#000', 0.07),
          }}
        >
          <Box sx={{ display: 'flex', alignItems: 'center', gap: 0.25, flex: 1 }}>
            <Tooltip
              title={
                plan.enabled
                  ? t('backupPlans.status.clickToDisable')
                  : t('backupPlans.status.clickToEnable')
              }
              arrow
            >
              <Box
                component="label"
                sx={{
                  display: 'flex',
                  alignItems: 'center',
                  gap: 0.25,
                  cursor: planIsToggling ? 'default' : 'pointer',
                  userSelect: 'none',
                  pr: 0.75,
                }}
              >
                <Switch
                  checked={plan.enabled}
                  size="small"
                  color="success"
                  disabled={planIsToggling}
                  onChange={onToggle}
                  slotProps={{
                    input: {
                      'aria-label': `${
                        plan.enabled
                          ? t('backupPlans.status.clickToDisable')
                          : t('backupPlans.status.clickToEnable')
                      }: ${plan.name}`,
                    },
                  }}
                />
                <Typography
                  variant="caption"
                  sx={{
                    fontWeight: 600,
                    fontSize: '0.7rem',
                    color: plan.enabled ? 'success.main' : 'text.disabled',
                    lineHeight: 1,
                  }}
                >
                  {plan.enabled
                    ? t('backupPlans.status.enabled')
                    : t('backupPlans.status.disabled')}
                </Typography>
              </Box>
            </Tooltip>

            <Box
              sx={{
                width: '1px',
                height: 18,
                bgcolor: isDark ? alpha('#fff', 0.1) : alpha('#000', 0.1),
                mx: 0.25,
                flexShrink: 0,
              }}
            />

            <Tooltip title={t('backupPlans.actions.history', { defaultValue: 'History' })} arrow>
              <span>
                <IconButton
                  size="small"
                  onClick={onViewHistory}
                  disabled={!hasRunHistory}
                  aria-label={t('backupPlans.actions.history', { defaultValue: 'History' })}
                  sx={coloredIconBtnSx('info')}
                >
                  <History size={16} />
                </IconButton>
              </span>
            </Tooltip>

            <Tooltip
              title={t('backupPlans.actions.viewRepositories', {
                defaultValue: 'View repositories',
              })}
              arrow
            >
              <IconButton
                size="small"
                onClick={onViewRepositories}
                aria-label={t('backupPlans.actions.viewRepositories', {
                  defaultValue: 'View repositories',
                })}
                sx={coloredIconBtnSx('primary')}
              >
                <Database size={16} />
              </IconButton>
            </Tooltip>

            <Box
              sx={{
                width: '1px',
                height: 18,
                bgcolor: isDark ? alpha('#fff', 0.1) : alpha('#000', 0.1),
                mx: 0.25,
                flexShrink: 0,
              }}
            />
            <Tooltip
              title={
                planIsDeleting ? t('common.buttons.deleting') : t('backupPlans.actions.delete')
              }
              arrow
            >
              <span>
                <IconButton
                  size="small"
                  onClick={onDelete}
                  disabled={planIsDeleting}
                  aria-label={t('backupPlans.actions.delete')}
                  sx={{
                    ...iconBtnSx,
                    color: alpha(theme.palette.error.main, 0.75),
                    '&:hover': {
                      color: theme.palette.error.main,
                      bgcolor: alpha(theme.palette.error.main, 0.1),
                    },
                  }}
                >
                  {planIsDeleting ? (
                    <CircularProgress size={14} color="inherit" />
                  ) : (
                    <Trash2 size={16} />
                  )}
                </IconButton>
              </span>
            </Tooltip>
          </Box>

          <Box sx={{ display: 'flex', alignItems: 'center', gap: 0.75, flexShrink: 0 }}>
            <Tooltip title={runTooltip} placement="top">
              {/* A disabled button gets no events, so the wrapper takes the
                  click (and the keyboard) while the plan locks the run. */}
              <span
                {...(planBlockedByLicense && onLockedRun
                  ? {
                      role: 'button',
                      tabIndex: 0,
                      onClick: onLockedRun,
                      onKeyDown: (event: KeyboardEvent) => {
                        if (event.key !== 'Enter' && event.key !== ' ') return
                        event.preventDefault()
                        onLockedRun()
                      },
                      style: { cursor: 'pointer', display: 'inline-flex' },
                    }
                  : {})}
              >
                <Button
                  variant="contained"
                  size="small"
                  color="success"
                  startIcon={
                    planIsStarting ? (
                      <CircularProgress size={12} color="inherit" />
                    ) : (
                      <Play size={13} />
                    )
                  }
                  disabled={runDisabled}
                  onClick={onRun}
                  sx={{
                    fontSize: '0.78rem',
                    height: 30,
                    flexShrink: 0,
                    px: { xs: 0.85, sm: 1.5 },
                    minWidth: 'unset',
                    textTransform: 'none',
                    '& .MuiButton-startIcon': {
                      mr: { xs: 0, sm: 0.5 },
                      ml: { xs: 0, sm: '-2px' },
                    },
                  }}
                >
                  <Box component="span" sx={{ display: { xs: 'none', sm: 'inline' } }}>
                    {t('backupPlans.actions.run')}
                  </Box>
                </Button>
              </span>
            </Tooltip>
          </Box>
        </Box>
      </Box>
    </Box>
  )
}
