import { useMutation, useQueryClient } from '@tanstack/react-query'
import { toast } from 'react-hot-toast'
import { thisMachineAPI } from '../../services/api'
import { EventAction, EventCategory, failureProps, trackEvent } from '../../utils/analytics'
import { translateBackendKey } from '../../utils/translateBackendKey'
import i18n from '../../i18n'

const DOWNLOAD_FAILED = 'download-failed'

export interface RecoveryKit {
  code: string
  filename: string
  kit_b64: string
  fingerprint: string
}

function saveFile(kit: RecoveryKit) {
  const bytes = Uint8Array.from(atob(kit.kit_b64), (c) => c.charCodeAt(0))
  const url = URL.createObjectURL(new Blob([bytes], { type: 'application/json' }))
  const a = document.createElement('a')
  a.href = url
  a.download = kit.filename
  document.body.appendChild(a)
  a.click()
  document.body.removeChild(a)
  setTimeout(() => URL.revokeObjectURL(url), 100)
}

// eslint-disable-next-line @typescript-eslint/no-explicit-any
const message = (error: any) =>
  translateBackendKey(error?.response?.data?.detail) || i18n.t('recoveryKit.failed')

export function useRecoveryKit() {
  const queryClient = useQueryClient()
  const create = useMutation<RecoveryKit, string>({
    mutationFn: () =>
      thisMachineAPI
        .createRecoveryKit()
        .then((r) => r.data)
        .catch((error) => {
          trackEvent(EventCategory.THIS_MACHINE, EventAction.FAIL, {
            operation: 'recovery_kit',
            stage: 'create',
            ...failureProps(error),
          })
          return Promise.reject(message(error))
        }),
  })
  const save = useMutation({
    mutationFn: async (kit: RecoveryKit) => {
      try {
        saveFile(kit)
      } catch {
        throw new Error(DOWNLOAD_FAILED)
      }
      await thisMachineAPI.recoveryKitSaved(kit.fingerprint)
    },
    onSuccess: () =>
      trackEvent(EventCategory.THIS_MACHINE, EventAction.COMPLETE, { operation: 'recovery_kit' }),
    // After the file is saved, only the record can fail; say which.
    onError: (error) => {
      const download = error.message === DOWNLOAD_FAILED
      trackEvent(EventCategory.THIS_MACHINE, EventAction.FAIL, {
        operation: 'recovery_kit',
        stage: download ? 'download' : 'record',
        ...(download ? { error_class: 'unknown' } : failureProps(error)),
      })
      toast.error(
        i18n.t(
          error.message === DOWNLOAD_FAILED
            ? 'recoveryKit.downloadFailed'
            : 'recoveryKit.saveFailed'
        )
      )
    },
    onSettled: () => queryClient.invalidateQueries({ queryKey: ['this-machine'] }),
  })
  return { create, save }
}
