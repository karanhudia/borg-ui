import { useState } from 'react'
import { Alert, Box, Button, Stack, Typography } from '@mui/material'
import { useTranslation } from 'react-i18next'
import CategoryToken from '../CategoryToken'
import CancelJobDialog from '../CancelJobDialog'
import { getApiErrorDetail } from '../../utils/apiErrors'
import { translateBackendKey } from '../../utils/translateBackendKey'
import type { OperationItem } from '../../types/operations'

interface CurrentRunListProps {
  operations: OperationItem[]
  // The cancel route wants operator on the repository (admin for a system
  // operation); without it the row offers nothing that would 403.
  canCancel: boolean
  onCancel: (operation: OperationItem) => Promise<unknown>
}

const ACTIVE = new Set(['queued', 'running'])

// The operations of a repository's current run, each one the server marks
// cancellable with its own Cancel (#1077). A running executor stops only at its next
// check, so an accepted cancel (here, or as the server reports it after the
// dialog reopens) reads "Cancellation requested" until the operation's
// status moves on; whatever it moves to (cancelled, or the
// verdict of a run that finished first) is shown as it is.
export default function CurrentRunList({ operations, canCancel, onCancel }: CurrentRunListProps) {
  const { t } = useTranslation()
  const [confirmingId, setConfirmingId] = useState<number | null>(null)
  const [submitting, setSubmitting] = useState(false)
  const [requested, setRequested] = useState<Set<number>>(() => new Set())
  const [failed, setFailed] = useState<string | null>(null)

  // The prompt follows the row as it is now: a queued operation that starts
  // while the prompt is open gets the running wording, and one that can no
  // longer be cancelled closes it.
  const isCancellable = (op: OperationItem) => ACTIVE.has(op.status) && op.cancellable !== false
  const found = operations.find((op) => op.id === confirmingId)
  const confirming = found && isCancellable(found) ? found : null

  const kindLabel = (op: OperationItem) =>
    t(`operations.kind.${op.kind}`, { defaultValue: op.kind })

  const confirm = async () => {
    if (!confirming) return
    const op = confirming
    setSubmitting(true)
    setFailed(null)
    try {
      await onCancel(op)
      setRequested((current) => new Set(current).add(op.id))
    } catch (error) {
      // A 409 (finished meanwhile, or a running kind that cannot stop)
      // closes the prompt with the server's own words.
      setFailed(
        translateBackendKey(
          getApiErrorDetail(error),
          'operations.background.cancelOperation.failed'
        )
      )
    } finally {
      setSubmitting(false)
      setConfirmingId(null)
    }
  }

  return (
    <Stack spacing={1}>
      {operations.map((op) => {
        const active = ACTIVE.has(op.status)
        const pending = active && (requested.has(op.id) || op.cancel_requested === true)
        return (
          <Box key={op.id} sx={{ display: 'flex', alignItems: 'center', gap: 1, minHeight: 32 }}>
            <CategoryToken category={op.category} />
            <Typography variant="body2">{kindLabel(op)}</Typography>
            <Typography variant="caption" color="text.secondary" sx={{ ml: 'auto' }}>
              {pending
                ? t('operations.background.cancelOperation.requested')
                : t(`operations.status.${op.status}`)}
            </Typography>
            {canCancel && (
              // A fixed slot, so the statuses line up whether a row offers
              // Cancel or not.
              <Box sx={{ width: 88, display: 'flex', justifyContent: 'flex-end', flexShrink: 0 }}>
                {isCancellable(op) && !pending && (
                  <Button
                    size="small"
                    color="error"
                    aria-label={t('operations.background.cancelOperation.ariaLabel', {
                      kind: kindLabel(op),
                    })}
                    onClick={() => setConfirmingId(op.id)}
                  >
                    {t('operations.background.cancelOperation.action')}
                  </Button>
                )}
              </Box>
            )}
          </Box>
        )
      })}
      {failed && (
        <Alert severity="error" onClose={() => setFailed(null)}>
          {failed}
        </Alert>
      )}
      <CancelJobDialog
        open={confirming != null}
        onClose={() => !submitting && setConfirmingId(null)}
        onConfirm={confirm}
        busy={submitting}
        title={t('operations.background.cancelOperation.title')}
        message={
          confirming
            ? t(
                confirming.status === 'queued'
                  ? 'operations.background.cancelOperation.queuedMessage'
                  : 'operations.background.cancelOperation.runningMessage'
              )
            : undefined
        }
        confirmLabel={t('operations.background.cancelOperation.confirm')}
        dismissLabel={t('operations.background.cancelOperation.keep')}
      />
    </Stack>
  )
}
