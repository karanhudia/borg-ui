import { useState } from 'react'
import {
  Alert,
  Box,
  Button,
  DialogActions,
  DialogContent,
  DialogTitle,
  Skeleton,
  Stack,
  Typography,
} from '@mui/material'
import { CircleCheck, History, ShieldCheck } from 'lucide-react'
import { useTranslation } from 'react-i18next'
import ResponsiveDialog from '../shared/ResponsiveDialog'
import QuickStartChoiceCard from '../quick-start/QuickStartChoiceCard'
import { formatBytes } from '../../utils/dateUtils'
import type { ThisMachineEstimate } from '../../pages/dashboard-v3/useThisMachine'

type Choice = 'fresh' | 'restore'

export interface WelcomeDialogProps {
  open: boolean
  estimate?: ThisMachineEstimate
  estimateLoading?: boolean
  starting?: boolean
  error?: string | null
  /** Set once This machine is set up: whether its first snapshot started. */
  done?: 'started' | 'notStarted'
  onStartFresh: () => void
  onRestore: () => void
  onClose: () => void
  /** From the done step: open Quick Start for something else. */
  onQuickStart?: () => void
}

/** First start on an empty install: protect this machine, or bring a Borg UI back. */
export function WelcomeDialog(props: WelcomeDialogProps) {
  const { t } = useTranslation()
  const [choice, setChoice] = useState<Choice>('fresh')
  if (props.done) return <WelcomeDone {...props} done={props.done} />
  const size = props.estimate
    ? t(props.estimate.complete ? 'welcome.fresh.size' : 'welcome.fresh.sizePartial', {
        size: formatBytes(props.estimate.bytes),
      })
    : null
  return (
    <ResponsiveDialog
      open={props.open}
      // Not while setting up: Quick Start opens when it finishes.
      onClose={props.starting ? undefined : props.onClose}
      maxWidth="sm"
      fullWidth
    >
      <DialogTitle>{t('welcome.title')}</DialogTitle>
      <DialogContent>
        <Stack spacing={1.5}>
          <Typography variant="body2" sx={{ color: 'text.secondary' }}>
            {t('welcome.subtitle')}
          </Typography>
          <Stack role="radiogroup" aria-label={t('welcome.title')} spacing={1}>
            <QuickStartChoiceCard
              icon={<ShieldCheck size={20} />}
              title={t('welcome.fresh.title')}
              description={
                <>
                  {t('welcome.fresh.body')}{' '}
                  {props.estimateLoading ? (
                    <Skeleton
                      component="span"
                      width={120}
                      sx={{ display: 'inline-block', verticalAlign: 'middle' }}
                    />
                  ) : (
                    size
                  )}{' '}
                  {t('welcome.fresh.more')}
                </>
              }
              selected={choice === 'fresh'}
              onSelect={() => setChoice('fresh')}
            />
            <QuickStartChoiceCard
              icon={<History size={20} />}
              title={t('welcome.restore.title')}
              description={t('welcome.restore.body')}
              selected={choice === 'restore'}
              onSelect={() => setChoice('restore')}
            />
          </Stack>
          {choice === 'fresh' && props.estimate?.in_data_volume && (
            <Alert severity="info" variant="outlined">
              {t('welcome.fresh.dataVolume')}
            </Alert>
          )}
          {props.error && (
            <Alert severity="error" variant="outlined" role="alert">
              {props.error}
            </Alert>
          )}
        </Stack>
      </DialogContent>
      <DialogActions sx={{ px: 3, pb: 2.5 }}>
        <Button onClick={props.onClose} disabled={props.starting} sx={{ minHeight: 40 }}>
          {t('welcome.skip')}
        </Button>
        <Button
          variant="contained"
          disabled={props.starting}
          onClick={choice === 'fresh' ? props.onStartFresh : props.onRestore}
          sx={{ minHeight: 40 }}
        >
          {choice === 'fresh'
            ? props.starting
              ? t('welcome.fresh.starting')
              : t('welcome.fresh.start')
            : t('welcome.restore.start')}
        </Button>
      </DialogActions>
    </ResponsiveDialog>
  )
}

/** After setup: say it worked, then let the user choose whether to back up more. */
function WelcomeDone(props: WelcomeDialogProps & { done: 'started' | 'notStarted' }) {
  const { t } = useTranslation()
  return (
    <ResponsiveDialog open={props.open} onClose={props.onClose} maxWidth="sm" fullWidth>
      <DialogTitle sx={{ display: 'flex', alignItems: 'center', gap: 1 }}>
        <Box component="span" sx={{ display: 'flex', color: 'success.main' }}>
          <CircleCheck size={22} aria-hidden />
        </Box>
        {t('welcome.done.title')}
      </DialogTitle>
      <DialogContent>
        <Stack spacing={1.5}>
          <Typography role="status" variant="body2" sx={{ color: 'text.secondary' }}>
            {t(props.done === 'started' ? 'welcome.done.started' : 'welcome.done.notStarted')}
          </Typography>
          {props.estimate?.in_data_volume && (
            <Alert severity="info" variant="outlined">
              {t('welcome.fresh.dataVolume')}
            </Alert>
          )}
          <Box
            sx={{
              p: 2,
              borderRadius: 2,
              border: 1,
              borderColor: 'divider',
              bgcolor: 'action.hover',
            }}
          >
            <Typography variant="subtitle2">{t('welcome.done.nextTitle')}</Typography>
            <Typography variant="body2" sx={{ color: 'text.secondary', mt: 0.5 }}>
              {t('welcome.done.nextBody')}
            </Typography>
          </Box>
        </Stack>
      </DialogContent>
      <DialogActions sx={{ px: 3, pb: 2.5 }}>
        <Button onClick={props.onClose} sx={{ minHeight: 40 }}>
          {t('welcome.done.finish')}
        </Button>
        <Button variant="contained" onClick={props.onQuickStart} sx={{ minHeight: 40 }}>
          {t('welcome.done.quickStart')}
        </Button>
      </DialogActions>
    </ResponsiveDialog>
  )
}
