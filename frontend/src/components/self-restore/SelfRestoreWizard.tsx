import { useEffect, useState } from 'react'
import { Box, Button, Stack } from '@mui/material'
import { CheckCircle2, History, KeyRound } from 'lucide-react'
import { useTranslation } from 'react-i18next'
import WizardDialog, { type WizardStep } from '../shared/WizardDialog'
import { thisMachineAPI } from '../../services/api'
import { useWizardFunnel } from '../../hooks/useWizardFunnel'
import { EventAction, EventCategory, failureProps, trackEvent } from '../../utils/analytics'
import { translateBackendKey } from '../../utils/translateBackendKey'
import { SelfRestoreConfirmStep } from './SelfRestoreConfirmStep'
import { SelfRestoreKitStep } from './SelfRestoreKitStep'
import { SelfRestoreSnapshotStep } from './SelfRestoreSnapshotStep'
import { sourceForm, sourceReady, type RestorableArchive, type RestoreSource } from './types'
import { waitForRestart } from './waitForRestart'

type StepKey = 'kit' | 'snapshot' | 'confirm'

export interface SelfRestoreWizardViewProps {
  open: boolean
  step: StepKey
  /** False from the dashboard: this machine's repositories are the source. */
  withKitStep: boolean
  source: RestoreSource
  archives: RestorableArchive[]
  selected: string | null
  busy?: boolean
  error?: string | null
  restarting?: boolean
  stuck?: boolean
  onSourceChange: (source: RestoreSource) => void
  onSelect: (archive: string) => void
  onBack: () => void
  onNext: () => void
  onRestore: () => void
  onClose: () => void
}

export function SelfRestoreWizardView(props: SelfRestoreWizardViewProps) {
  const { t } = useTranslation()
  const keys: StepKey[] = props.withKitStep
    ? ['kit', 'snapshot', 'confirm']
    : ['snapshot', 'confirm']
  const meta: Record<StepKey, WizardStep> = {
    kit: { key: 'security', label: t('selfRestore.steps.kit'), icon: <KeyRound size={16} /> },
    snapshot: {
      key: 'source',
      label: t('selfRestore.steps.snapshot'),
      icon: <History size={16} />,
    },
    confirm: {
      key: 'review',
      label: t('selfRestore.steps.confirm'),
      icon: <CheckCircle2 size={16} />,
    },
  }
  const index = keys.indexOf(props.step)
  const canNext =
    props.step === 'kit'
      ? sourceReady(props.source)
      : props.archives.some((a) => a.archive === props.selected && a.compatible)
  const footer = props.restarting ? null : (
    <Stack direction="row" spacing={1} sx={{ px: 3, py: 2, justifyContent: 'space-between' }}>
      <Button
        onClick={props.onClose}
        // A restore request in flight may already be staging; let it answer.
        disabled={props.busy && props.step === 'confirm'}
        sx={{ minHeight: 40 }}
      >
        {t('common.buttons.cancel')}
      </Button>
      <Stack direction="row" spacing={1}>
        {index > 0 && (
          <Button onClick={props.onBack} disabled={props.busy} sx={{ minHeight: 40 }}>
            {t('common.buttons.back')}
          </Button>
        )}
        {props.step === 'confirm' ? (
          <Button
            variant="contained"
            color="error"
            onClick={props.onRestore}
            disabled={props.busy}
            sx={{ minHeight: 40 }}
          >
            {t('selfRestore.confirm.restore')}
          </Button>
        ) : (
          <Button
            variant="contained"
            onClick={props.onNext}
            disabled={!canNext || props.busy}
            sx={{ minHeight: 40 }}
          >
            {props.busy ? t('selfRestore.opening') : t('common.buttons.next')}
          </Button>
        )}
      </Stack>
    </Stack>
  )
  return (
    <WizardDialog
      open={props.open}
      onClose={
        props.restarting || (props.busy && props.step === 'confirm') ? undefined : props.onClose
      }
      title={t('selfRestore.title')}
      subtitle={t('selfRestore.subtitle')}
      steps={keys.map((key) => meta[key])}
      currentStep={index}
      footer={footer}
      maxWidth="sm"
      PaperProps={{ sx: { height: { md: 'auto' } } }}
      // Size to the step and line it up with the title. The shared shell sets these per
      // breakpoint, so a plain value loses.
      stepContentSx={{
        minHeight: { md: 0 },
        flex: { md: '0 1 auto' },
        // 4px each side keeps the cards' focus outline inside the scroll box; the
        // negative margin keeps the content on the title's inset.
        px: { xs: 0.5, sm: 0.5 },
        mx: -0.5,
        pt: { xs: 0, sm: 0 },
        pb: { xs: 1, sm: 1 },
      }}
    >
      <Box>
        {props.step === 'kit' && (
          <SelfRestoreKitStep
            source={props.source}
            error={props.error}
            onChange={props.onSourceChange}
          />
        )}
        {props.step === 'snapshot' && (
          <SelfRestoreSnapshotStep
            archives={props.archives}
            selected={props.selected}
            busy={props.busy}
            error={props.error}
            onSelect={props.onSelect}
          />
        )}
        {props.step === 'confirm' && (
          <SelfRestoreConfirmStep
            archive={props.selected ?? ''}
            restarting={props.restarting}
            stuck={props.stuck}
            error={props.error}
          />
        )}
      </Box>
    </WizardDialog>
  )
}

// eslint-disable-next-line @typescript-eslint/no-explicit-any
const errorText = (error: any) => translateBackendKey(error?.response?.data?.detail)

/** Brings Borg UI back from its own backups. `thisMachine`: from the dashboard. */
export default function SelfRestoreWizard({
  open,
  onClose,
  thisMachine = false,
}: {
  open: boolean
  onClose: () => void
  thisMachine?: boolean
}) {
  const initial: RestoreSource = thisMachine
    ? { kind: 'this_machine' }
    : { kind: 'kit', file: null, code: '' }
  const [step, setStep] = useState<StepKey>(thisMachine ? 'snapshot' : 'kit')
  const [source, setSource] = useState<RestoreSource>(initial)
  // The source the listed snapshots came from; the restore uses it, not
  // whatever was typed since.
  const [listedFrom, setListedFrom] = useState<RestoreSource>(initial)
  const [archives, setArchives] = useState<RestorableArchive[]>([])
  const [selected, setSelected] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [restarting, setRestarting] = useState(false)
  const [stuck, setStuck] = useState(false)
  // Kit: a new install bringing its Borg UI back. This machine: rolling back here.
  const analytics = { source: thisMachine ? 'this_machine' : 'kit' }
  const funnel = useWizardFunnel({
    category: EventCategory.WIZARD,
    open,
    step,
    props: { wizard: 'self_restore', ...analytics },
  })

  const inspect = async () => {
    setBusy(true)
    setError(null)
    const from = source
    try {
      const response = await thisMachineAPI.inspectRestore(sourceForm(from))
      const found: RestorableArchive[] = response.data
      setListedFrom(from)
      setArchives(found)
      setSelected(found.find((a) => a.compatible)?.archive ?? null)
      setStep('snapshot')
    } catch (caught) {
      // A wrong code or an unreachable repository: where restores stall.
      trackEvent(EventCategory.THIS_MACHINE, EventAction.FAIL, {
        operation: 'restore_inspect',
        ...analytics,
        ...failureProps(caught),
      })
      setError(errorText(caught))
    } finally {
      setBusy(false)
    }
  }

  // From the dashboard there is no kit step: list right away.
  useEffect(() => {
    if (open && thisMachine) void inspect()
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, thisMachine])

  const restore = async () => {
    const chosen = archives.find((a) => a.archive === selected)
    if (!chosen) return
    setBusy(true)
    setError(null)
    try {
      await thisMachineAPI.restore(
        sourceForm(listedFrom, {
          archive: chosen.archive,
          repository_index: String(chosen.repository_index),
          ...(chosen.repository_path ? { repository_path: chosen.repository_path } : {}),
        })
      )
      trackEvent(EventCategory.THIS_MACHINE, EventAction.COMPLETE, {
        operation: 'restore',
        ...analytics,
      })
      setRestarting(true)
      void waitForRestart({ onSlow: () => setStuck(true) })
    } catch (caught) {
      trackEvent(EventCategory.THIS_MACHINE, EventAction.FAIL, {
        operation: 'restore',
        ...analytics,
        ...failureProps(caught),
      })
      setError(errorText(caught))
      setBusy(false)
    }
  }

  return (
    <SelfRestoreWizardView
      open={open}
      step={step}
      withKitStep={!thisMachine}
      source={source}
      archives={archives}
      selected={selected}
      busy={busy}
      error={error}
      restarting={restarting}
      stuck={stuck}
      onSourceChange={(next) => {
        setSource(next)
        setError(null)
      }}
      onSelect={setSelected}
      onBack={() => {
        setError(null)
        setStep(step === 'confirm' ? 'snapshot' : 'kit')
      }}
      onNext={() => (step === 'kit' ? void inspect() : setStep('confirm'))}
      onRestore={() => void restore()}
      onClose={() => {
        if (!restarting) funnel.cancel()
        onClose()
      }}
    />
  )
}
