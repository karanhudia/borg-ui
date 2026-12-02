import { useEffect } from 'react'
import { Button, Stack } from '@mui/material'
import { toast } from 'react-hot-toast'
import i18n from '../../i18n'
import type { ThisMachineStatus } from './useThisMachine'

const SEEN_KEY = 'borg-ui.selfRestore.seen'

function seen(at: string): boolean {
  try {
    return localStorage.getItem(SEEN_KEY) === at
  } catch {
    return false
  }
}

function markSeen(at: string) {
  try {
    localStorage.setItem(SEEN_KEY, at)
  } catch {
    // Storage blocked: the notice may show again, which is harmless.
  }
}

/** After a restart, says once whether the Borg UI restore took. When files
 *  were left for a person to put back, it stays until they close it. */
export function useLastRestoreNotice(last: ThisMachineStatus['last_restore'] | undefined) {
  useEffect(() => {
    const at = last?.at
    if (!last || !at || seen(at)) return
    if (last.status === 'applied') {
      markSeen(at)
      toast.success(i18n.t('selfRestore.applied'))
      return
    }
    if (!last.recovery_error) {
      markSeen(at)
      toast.error(i18n.t('selfRestore.rolledBack', { error: last.error ?? '' }), {
        duration: 10_000,
      })
      return
    }
    const message = i18n.t('selfRestore.rolledBackPartial', {
      error: last.error ?? '',
      dir: last.rollback_dir ?? '',
    })
    toast.error(
      (shown) => (
        <Stack spacing={1} sx={{ alignItems: 'flex-start' }}>
          <span>{message}</span>
          <Button
            size="small"
            onClick={() => {
              markSeen(at)
              toast.dismiss(shown.id)
            }}
          >
            {i18n.t('common.buttons.close')}
          </Button>
        </Stack>
      ),
      { id: `self-restore-${at}`, duration: Infinity }
    )
  }, [last])
}
