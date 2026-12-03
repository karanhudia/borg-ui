import { useMemo, useState } from 'react'
import { Alert, Box, Button, ToggleButton, ToggleButtonGroup } from '@mui/material'
import { useTranslation } from 'react-i18next'
import { Pencil } from 'lucide-react'
import RepositoryScriptsTab, { type HookType } from './RepositoryScriptsTab'
import { ScriptLane, ScriptRow, type ScriptLaneAction } from './ScriptLane'

type OnFailureMode = 'fail' | 'continue' | 'skip'
type ScriptKind = 'backup' | 'restore'

interface LaneDefinition {
  hook: HookType
  titleKey: string
  /** Backup hooks also take one inline script; restore hooks (#1518) do not. */
  inline?: 'pre' | 'post'
}

const LANES: Record<ScriptKind, LaneDefinition[]> = {
  backup: [
    { hook: 'pre-backup', titleKey: 'repositoryScriptsSection.preBackup', inline: 'pre' },
    { hook: 'post-backup', titleKey: 'repositoryScriptsSection.postBackup', inline: 'post' },
  ],
  restore: [
    { hook: 'pre-restore', titleKey: 'repositoryScriptsSection.preRestore' },
    { hook: 'post-restore', titleKey: 'repositoryScriptsSection.postRestore' },
  ],
}

const HOOKS: HookType[] = ['pre-backup', 'post-backup', 'pre-restore', 'post-restore']

interface RepositoryScriptsSectionProps {
  repositoryId?: number | null
  // Inline scripts
  preBackupScript: string
  postBackupScript: string
  onPreBackupScriptChange: (value: string) => void
  onPostBackupScriptChange: (value: string) => void
  preHookTimeout?: number
  postHookTimeout?: number
  hookFailureMode?: OnFailureMode
  // The inline script editors live with the step that owns their state
  onOpenPreScriptDialog: () => void
  onOpenPostScriptDialog: () => void
  // An agent repository runs only scripts its agent publishes: no inline
  // script is offered, and one stored from before is shown as never run.
  agentRepository?: boolean
}

export default function RepositoryScriptsSection({
  repositoryId,
  preBackupScript,
  postBackupScript,
  onPreBackupScriptChange,
  onPostBackupScriptChange,
  preHookTimeout = 300,
  postHookTimeout = 300,
  hookFailureMode = 'fail',
  onOpenPreScriptDialog,
  onOpenPostScriptDialog,
  agentRepository = false,
}: RepositoryScriptsSectionProps) {
  const { t } = useTranslation()
  const [kind, setKind] = useState<ScriptKind>('backup')
  const [adding, setAdding] = useState<HookType | null>(null)
  const [counts, setCounts] = useState<Record<HookType, number>>({
    'pre-backup': 0,
    'post-backup': 0,
    'pre-restore': 0,
    'post-restore': 0,
  })
  // Stable per hook: the tab refetches whenever its callback changes.
  const countSetters = useMemo(
    () =>
      Object.fromEntries(
        HOOKS.map((hook) => [
          hook,
          (count: number) =>
            setCounts((prev) => (prev[hook] === count ? prev : { ...prev, [hook]: count })),
        ])
      ) as Record<HookType, (count: number) => void>,
    []
  )

  const inline = {
    pre: {
      value: preBackupScript,
      onChange: onPreBackupScriptChange,
      onOpen: onOpenPreScriptDialog,
      timeout: preHookTimeout,
    },
    post: {
      value: postBackupScript,
      onChange: onPostBackupScriptChange,
      onOpen: onOpenPostScriptDialog,
      timeout: postHookTimeout,
    },
  }

  // An inline script is replaced by the first library script, so it shows
  // only while its hook has none.
  const showsInline = (lane: LaneDefinition) =>
    !!lane.inline && !agentRepository && !!inline[lane.inline].value && counts[lane.hook] === 0

  const kindCount = (k: ScriptKind) =>
    LANES[k].reduce((sum, lane) => sum + counts[lane.hook] + (showsInline(lane) ? 1 : 0), 0)

  const inlineCaption = (lane: LaneDefinition) =>
    [
      `${inline[lane.inline!].timeout}s`,
      lane.inline === 'pre' && hookFailureMode === 'continue'
        ? t('repositoryScripts.caption.continuesOnError')
        : lane.inline === 'pre' && hookFailureMode === 'skip'
          ? t('repositoryScripts.caption.skipsGracefully')
          : null,
    ]
      .filter(Boolean)
      .join(' · ')

  const laneActions = (lane: LaneDefinition): ScriptLaneAction[] => {
    const actions: ScriptLaneAction[] = []
    if (repositoryId) {
      actions.push({
        label: t(
          agentRepository
            ? 'repositoryScriptsSection.fromAgent'
            : 'repositoryScriptsSection.fromLibrary'
        ),
        onClick: () => setAdding(lane.hook),
      })
    }
    if (lane.inline && !agentRepository && !inline[lane.inline].value && counts[lane.hook] === 0) {
      actions.push({
        label: t('repositoryScriptsSection.writeInline'),
        onClick: inline[lane.inline].onOpen,
      })
    }
    return actions
  }

  const renderLane = (lane: LaneDefinition, visible: boolean) => {
    const inlineState = lane.inline ? inline[lane.inline] : null
    const staleInline = agentRepository && !!inlineState?.value
    const hasInlineRow = showsInline(lane)

    return (
      // Every lane stays mounted so the switch can count all four hooks.
      // ponytail: one fetch per hook, one shared fetch if this gets slow.
      <Box key={lane.hook} hidden={!visible}>
        <ScriptLane
          title={t(lane.titleKey)}
          actions={laneActions(lane)}
          note={
            repositoryId
              ? undefined
              : t(
                  agentRepository
                    ? 'repositoryScriptsSection.createFirstAgent'
                    : 'repositoryScriptsSection.createFirst'
                )
          }
          isEmpty={counts[lane.hook] === 0 && !hasInlineRow && !staleInline}
        >
          {staleInline && inlineState && (
            <Alert
              severity="warning"
              action={
                <Button color="inherit" size="small" onClick={() => inlineState.onChange('')}>
                  {t('repositoryScriptsSection.removeInline')}
                </Button>
              }
            >
              {t('repositoryScriptsSection.inlineNotRun')}
            </Alert>
          )}

          {hasInlineRow && inlineState && (
            <ScriptRow
              name={t('repositoryScriptsSection.inlineScript')}
              caption={inlineCaption(lane)}
              primaryAction={{
                label: t('repositoryScriptsSection.editInline'),
                icon: <Pencil size={16} />,
                onClick: inlineState.onOpen,
              }}
              menuActions={[
                {
                  label: t('repositoryScriptsSection.removeInline'),
                  onClick: () => inlineState.onChange(''),
                  destructive: true,
                },
              ]}
            />
          )}

          {repositoryId && (
            <RepositoryScriptsTab
              repositoryId={repositoryId}
              hookType={lane.hook}
              onScriptsChange={countSetters[lane.hook]}
              addOpen={adding === lane.hook}
              onAddClose={() => setAdding(null)}
              hasInlineScript={!!inlineState?.value}
              onClearInlineScript={inlineState ? () => inlineState.onChange('') : undefined}
              agentRepository={agentRepository}
            />
          )}
        </ScriptLane>
      </Box>
    )
  }

  return (
    <Box sx={{ display: 'flex', flexDirection: 'column', gap: 1.5 }}>
      <ToggleButtonGroup
        value={kind}
        exclusive
        size="small"
        onChange={(_, value: ScriptKind | null) => value && setKind(value)}
        aria-label={t('repositoryScriptsSection.kindLabel')}
        sx={{ alignSelf: 'flex-start' }}
      >
        {(['backup', 'restore'] as const).map((k) => (
          <ToggleButton key={k} value={k} sx={{ px: 2, gap: 1, textTransform: 'none' }}>
            {t(`repositoryScriptsSection.kind.${k}`)}
            <Box
              component="span"
              sx={{
                minWidth: 20,
                px: 0.75,
                borderRadius: 10,
                fontSize: '0.75rem',
                lineHeight: '20px',
                bgcolor: 'action.selected',
              }}
            >
              {kindCount(k)}
            </Box>
          </ToggleButton>
        ))}
      </ToggleButtonGroup>

      {(['backup', 'restore'] as const).flatMap((k) =>
        LANES[k].map((lane) => renderLane(lane, k === kind))
      )}
    </Box>
  )
}
