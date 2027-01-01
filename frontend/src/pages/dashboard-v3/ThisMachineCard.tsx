import { useEffect, useState } from 'react'
import {
  Box,
  Button,
  DialogActions,
  DialogContent,
  DialogTitle,
  Link,
  Stack,
  Typography,
} from '@mui/material'
import { alpha } from '@mui/material/styles'
import { useTranslation } from 'react-i18next'
import { Link as RouterLink } from 'react-router-dom'
import {
  AlertTriangle,
  Database,
  FolderX,
  KeyRound,
  Monitor,
  RefreshCw,
  Server,
  ShieldCheck,
  ShieldOff,
  XCircle,
  type LucideIcon,
} from 'lucide-react'
import { formatDistance } from 'date-fns'
import { formatBytes, parseBackendDate } from '../../utils/dateUtils'
import ResponsiveDialog from '../../components/shared/ResponsiveDialog'
import { ThisMachineNudge } from './ThisMachineNudge'
import { ThisMachineTimeline } from './ThisMachineTimeline'
import { useT, type Tokens } from './tokens'
import type {
  ThisMachineAdoptable,
  ThisMachineEstimate,
  ThisMachineState,
  ThisMachineStatus,
} from './useThisMachine'

export const READ_ALL_DOCS_URL =
  'https://docs.borgui.com/installation#reading-every-file-on-the-host'

export interface ThisMachineCardProps {
  status: ThisMachineStatus
  canManage: boolean
  estimate?: ThisMachineEstimate
  settingUp?: boolean
  repointing?: boolean
  adopting?: boolean
  now?: Date
  browseHref: (archiveId?: number) => string
  onAddDisk: () => void
  onAddServer: () => void
  onCopyToCloud: () => void
  onDismissNudge: () => void
  onSetUp: () => void
  onRepoint: () => void
  onAdopt?: (repositoryId: number) => void
  onAddDatabase?: (name: string) => void
  onSaveKit?: () => void
  onRestoreSettings?: () => void
}

const STATE_LOOK: Record<ThisMachineState, { icon: LucideIcon; color: (T: Tokens) => string }> = {
  protected: { icon: ShieldCheck, color: (T) => T.green },
  running: { icon: RefreshCw, color: (T) => T.blue },
  warning: { icon: AlertTriangle, color: (T) => T.amber },
  failed: { icon: XCircle, color: (T) => T.red },
  not_set_up: { icon: ShieldOff, color: (T) => T.textMuted },
}

function Fact({ label, value }: { label: string; value: string }) {
  const T = useT()
  return (
    <Box sx={{ minWidth: 0 }}>
      <Typography sx={{ fontSize: '0.6875rem', fontWeight: 500, color: T.textMuted }}>
        {label}
      </Typography>
      <Typography
        noWrap
        sx={{ fontSize: '0.8125rem', fontWeight: 600, color: T.textPrimary, mt: 0.25 }}
      >
        {value}
      </Typography>
    </Box>
  )
}

function Notice({
  icon: Icon,
  color,
  children,
}: {
  icon: LucideIcon
  color: string
  children: React.ReactNode
}) {
  const T = useT()
  return (
    <Stack direction="row" spacing={1} sx={{ alignItems: 'flex-start' }}>
      <Box sx={{ color, display: 'flex', pt: '3px' }}>
        <Icon size={14} aria-hidden />
      </Box>
      <Typography component="div" sx={{ fontSize: '0.8125rem', color: T.textPrimary }}>
        {children}
      </Typography>
    </Stack>
  )
}

const INLINE_BUTTON = {
  textTransform: 'none',
  p: 0,
  minWidth: 0,
  verticalAlign: 'baseline',
} as const

/** Re-point replaces the plan's folders and excludes with the defaults for this host. */
function RepointConfirmDialog({
  open,
  busy,
  onClose,
  onConfirm,
}: {
  open: boolean
  busy?: boolean
  onClose: () => void
  onConfirm: () => void
}) {
  const { t } = useTranslation()
  return (
    <ResponsiveDialog open={open} onClose={onClose} maxWidth="sm" fullWidth>
      <DialogTitle>{t('dashboard.thisMachine.repointConfirmTitle')}</DialogTitle>
      <DialogContent>
        <Typography variant="body2" sx={{ color: 'text.secondary' }}>
          {t('dashboard.thisMachine.repointConfirmBody')}
        </Typography>
      </DialogContent>
      <DialogActions>
        <Button onClick={onClose} disabled={busy}>
          {t('dashboard.thisMachine.repointConfirmCancel')}
        </Button>
        <Button onClick={onConfirm} variant="contained" color="warning" disabled={busy}>
          {t('dashboard.thisMachine.repointConfirm')}
        </Button>
      </DialogActions>
    </ResponsiveDialog>
  )
}

/** This machine's own repository was deleted (#1764): say so in place of
 *  figures that would read as never backed up, and let an admin choose the
 *  repository that holds its snapshots now. */
function NoRepositoryNotice({
  repositories,
  canManage,
  adopting,
  repointing,
  onAdopt,
  onRepoint,
}: {
  repositories: ThisMachineAdoptable[]
  canManage: boolean
  adopting?: boolean
  repointing?: boolean
  onAdopt?: (repositoryId: number) => void
  onRepoint: () => void
}) {
  const T = useT()
  const { t } = useTranslation()
  return (
    <Notice icon={Database} color={T.amber}>
      {t('dashboard.thisMachine.noRepository')}
      {canManage && (
        <Stack spacing={0.5} sx={{ mt: 0.75, alignItems: 'flex-start' }}>
          {repositories.length > 0 && onAdopt ? (
            <>
              <span>{t('dashboard.thisMachine.noRepositoryChoose')}</span>
              {repositories.map((repository) => (
                <Button
                  key={repository.id}
                  size="small"
                  title={repository.path}
                  onClick={() => onAdopt(repository.id)}
                  disabled={adopting}
                  sx={INLINE_BUTTON}
                >
                  {t('dashboard.thisMachine.useRepository', { name: repository.name })}
                </Button>
              ))}
            </>
          ) : (
            <span>
              {t('dashboard.thisMachine.noRepositoryNone')}{' '}
              <Button size="small" onClick={onRepoint} disabled={repointing} sx={INLINE_BUTTON}>
                {t('dashboard.thisMachine.createRepository')}
              </Button>
            </span>
          )}
        </Stack>
      )}
    </Notice>
  )
}

function SetupPrompt({
  estimate,
  settingUp,
  onSetUp,
}: Pick<ThisMachineCardProps, 'estimate' | 'settingUp' | 'onSetUp'>) {
  const T = useT()
  const { t } = useTranslation()
  return (
    <Stack
      direction={{ xs: 'column', sm: 'row' }}
      spacing={2}
      sx={{ alignItems: { sm: 'center' }, justifyContent: 'space-between' }}
    >
      <Box sx={{ maxWidth: 640 }}>
        <Typography sx={{ fontSize: '0.9375rem', fontWeight: 700, color: T.textPrimary }}>
          {t('dashboard.thisMachine.setupTitle')}
        </Typography>
        <Typography sx={{ fontSize: '0.8125rem', color: T.textMuted, mt: 0.5, lineHeight: 1.5 }}>
          {t('dashboard.thisMachine.setupBody')}
          {estimate && (
            <>
              {' '}
              {t(
                estimate.complete
                  ? 'dashboard.thisMachine.estimate'
                  : 'dashboard.thisMachine.estimatePartial',
                { size: formatBytes(estimate.bytes) }
              )}
            </>
          )}
        </Typography>
      </Box>
      <Button
        variant="contained"
        onClick={onSetUp}
        disabled={settingUp}
        sx={{
          minHeight: 40,
          textTransform: 'none',
          flexShrink: 0,
          alignSelf: { xs: 'flex-start' },
        }}
      >
        {settingUp ? t('dashboard.thisMachine.settingUp') : t('dashboard.thisMachine.setUp')}
      </Button>
    </Stack>
  )
}

export function ThisMachineCard(props: ThisMachineCardProps) {
  const { status, canManage } = props
  const [clock, setClock] = useState(() => Date.now())
  const [repointConfirmOpen, setRepointConfirmOpen] = useState(false)
  // Relative times move on while the dashboard stays open.
  useEffect(() => {
    if (props.now) return
    const timer = setInterval(() => setClock(Date.now()), 60_000)
    return () => clearInterval(timer)
  }, [props.now])
  const now = props.now?.getTime() ?? clock
  const relative = (value: string) =>
    formatDistance(parseBackendDate(value), new Date(now), { addSuffix: true })
  const T = useT()
  const { t } = useTranslation()
  if (!status.configured && !canManage) return null

  const look = STATE_LOOK[status.state]
  const color = look.color(T)
  const StateIcon = look.icon
  const dismissed =
    status.nudge_dismissed_until != null &&
    parseBackendDate(status.nudge_dismissed_until).getTime() > now
  // With no repository of its own, the nudge's actions have nothing to act on.
  const showNudge =
    status.configured && status.repository_id !== null && !status.off_machine && !dismissed
  const check = status.last_restore_check
  const checkValue = check?.finished_at
    ? t(
        check.status === 'completed' || check.status === 'completed_with_warnings'
          ? 'dashboard.thisMachine.restoreCheckPassed'
          : 'dashboard.thisMachine.restoreCheckFailed',
        { when: relative(check.finished_at) }
      )
    : t('dashboard.thisMachine.notYet')

  return (
    <Box
      component="section"
      aria-label={t('dashboard.thisMachine.title')}
      sx={{
        bgcolor: T.bgCard,
        border: `1px solid ${status.configured ? alpha(color, 0.33) : T.border}`,
        borderRadius: T.radius,
        px: { xs: 2, sm: 2.5 },
        py: { xs: 1.75, sm: 2 },
        mb: 2.5,
      }}
    >
      <Stack
        direction="row"
        useFlexGap
        sx={{
          alignItems: 'center',
          justifyContent: 'space-between',
          flexWrap: 'wrap',
          columnGap: 1.5,
          rowGap: 0.5,
          mb: 1.5,
        }}
      >
        <Stack direction="row" spacing={1} sx={{ alignItems: 'center', minWidth: 0 }}>
          <Monitor size={16} color={T.textMuted} aria-hidden />
          <Typography
            sx={{
              fontSize: '0.875rem',
              fontWeight: 600,
              color: T.textPrimary,
              whiteSpace: 'nowrap',
            }}
          >
            {t('dashboard.thisMachine.title')}
          </Typography>
          {status.configured && (
            <Stack
              direction="row"
              spacing={0.5}
              sx={{
                alignItems: 'center',
                color,
                bgcolor: alpha(color, 0.1),
                borderRadius: '999px',
                px: 1,
                py: 0.25,
              }}
            >
              <StateIcon size={12} aria-hidden />
              <Typography sx={{ fontSize: '0.75rem', fontWeight: 600, color }}>
                {t(`dashboard.thisMachine.state.${status.state}`)}
              </Typography>
            </Stack>
          )}
        </Stack>
        {status.configured && (
          // The negative margin lines the first label up with the card edge when it wraps.
          <Stack direction="row" spacing={1} sx={{ flexShrink: 0, mx: -1 }}>
            {canManage && status.self_backup_supported && props.onRestoreSettings && (
              <Button
                size="small"
                onClick={props.onRestoreSettings}
                sx={{ textTransform: 'none', minHeight: 36, px: 1 }}
              >
                {t('dashboard.thisMachine.restoreSettings')}
              </Button>
            )}
            {status.timeline.length > 0 && (
              <Button
                size="small"
                component={RouterLink}
                to={props.browseHref()}
                sx={{ textTransform: 'none', minHeight: 36, px: 1 }}
              >
                {t('dashboard.thisMachine.browse')}
              </Button>
            )}
          </Stack>
        )}
      </Stack>

      {!status.configured ? (
        <SetupPrompt
          estimate={props.estimate}
          settingUp={props.settingUp}
          onSetUp={props.onSetUp}
        />
      ) : (
        <Stack spacing={1.75}>
          {status.repository_id === null && !status.remote_only ? (
            <NoRepositoryNotice
              repositories={status.adoptable_repositories ?? []}
              canManage={canManage}
              adopting={props.adopting}
              repointing={props.repointing}
              onAdopt={props.onAdopt}
              onRepoint={props.onRepoint}
            />
          ) : (
            <>
              <Box
                sx={{
                  display: 'grid',
                  gridTemplateColumns: {
                    xs: 'repeat(2, minmax(0, 1fr))',
                    md: 'repeat(4, minmax(0, 1fr))',
                  },
                  gap: { xs: 1.5, md: 2 },
                }}
              >
                <Fact
                  label={t('dashboard.thisMachine.lastSnapshot')}
                  value={
                    status.last_snapshot_at
                      ? relative(status.last_snapshot_at)
                      : t('dashboard.thisMachine.never')
                  }
                />
                <Fact
                  label={t('dashboard.thisMachine.nextSnapshot')}
                  value={
                    status.next_snapshot_at
                      ? relative(status.next_snapshot_at)
                      : t('dashboard.thisMachine.notYet')
                  }
                />
                {!status.remote_only && (
                  <>
                    <Fact
                      label={t('dashboard.thisMachine.spaceUsed')}
                      value={status.space_used_bytes ? formatBytes(status.space_used_bytes) : '0 B'}
                    />
                    <Fact label={t('dashboard.thisMachine.restoreCheck')} value={checkValue} />
                  </>
                )}
              </Box>

              {status.remote_only ? (
                <Notice icon={Server} color={T.blue}>
                  {t('dashboard.thisMachine.remoteOnly')}{' '}
                  {canManage && (
                    <Button
                      size="small"
                      onClick={props.onRepoint}
                      disabled={props.repointing}
                      sx={INLINE_BUTTON}
                    >
                      {t('dashboard.thisMachine.addLocalCopy')}
                    </Button>
                  )}
                </Notice>
              ) : (
                <ThisMachineTimeline snapshots={status.timeline} browseHref={props.browseHref} />
              )}
            </>
          )}

          {status.sources_missing && (
            <Notice icon={FolderX} color={T.amber}>
              {t(
                status.repository_missing
                  ? 'dashboard.thisMachine.repositoryMissing'
                  : 'dashboard.thisMachine.moved'
              )}{' '}
              {canManage && (
                <Button
                  size="small"
                  onClick={() => setRepointConfirmOpen(true)}
                  disabled={props.repointing}
                  sx={{ textTransform: 'none', p: 0, minWidth: 0, verticalAlign: 'baseline' }}
                >
                  {t('dashboard.thisMachine.repoint')}
                </Button>
              )}
            </Notice>
          )}
          {(status.skipped_paths.length > 0 || !status.read_all_access) && (
            <Notice icon={AlertTriangle} color={T.amber}>
              {status.skipped_paths.length > 0
                ? t('dashboard.thisMachine.skipped', { count: status.skipped_paths.length })
                : t('dashboard.thisMachine.noReadAll')}{' '}
              <Link href={READ_ALL_DOCS_URL} target="_blank" rel="noopener noreferrer">
                {t('dashboard.thisMachine.grantReadAll')}
              </Link>
            </Notice>
          )}
          {!status.self_backup_supported ? (
            <Notice icon={AlertTriangle} color={T.amber}>
              {t('dashboard.thisMachine.selfBackupUnsupported')}
            </Notice>
          ) : (
            status.last_snapshot_at &&
            !status.self_backup_included_last_run &&
            status.state !== 'running' && (
              <Notice icon={AlertTriangle} color={T.amber}>
                {t('dashboard.thisMachine.selfBackupMissed')}
              </Notice>
            )
          )}
          {status.new_databases.map((name) => (
            <Notice key={name} icon={Database} color={T.blue}>
              {t('dashboard.thisMachine.newDatabase', { name })}{' '}
              {canManage && props.onAddDatabase && (
                <Button
                  size="small"
                  onClick={() => props.onAddDatabase?.(name)}
                  sx={{ textTransform: 'none', p: 0, minWidth: 0, verticalAlign: 'baseline' }}
                >
                  {t('dashboard.thisMachine.addDatabase')}
                </Button>
              )}
            </Notice>
          ))}
          {status.kit_prompt && canManage && props.onSaveKit && (
            <Notice icon={KeyRound} color={T.blue}>
              {t('recoveryKit.prompt')}{' '}
              <Button
                size="small"
                onClick={props.onSaveKit}
                sx={{ textTransform: 'none', p: 0, minWidth: 0, verticalAlign: 'baseline' }}
              >
                {t('recoveryKit.save')}
              </Button>
            </Notice>
          )}
          {showNudge && (
            <ThisMachineNudge
              inDataVolume={status.in_data_volume}
              canManage={canManage}
              onAddDisk={props.onAddDisk}
              onAddServer={props.onAddServer}
              onCopyToCloud={props.onCopyToCloud}
              onDismiss={props.onDismissNudge}
            />
          )}
        </Stack>
      )}
      <RepointConfirmDialog
        open={repointConfirmOpen}
        busy={props.repointing}
        onClose={() => setRepointConfirmOpen(false)}
        onConfirm={() => {
          setRepointConfirmOpen(false)
          props.onRepoint()
        }}
      />
    </Box>
  )
}
