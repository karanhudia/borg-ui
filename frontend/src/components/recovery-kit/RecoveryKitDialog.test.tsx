import { describe, expect, it, vi, beforeEach } from 'vitest'
import { fireEvent, screen, waitFor } from '@testing-library/react'
import { renderWithProviders } from '../../test/test-utils'
import RecoveryKitDialog, { RecoveryKitDialogView } from './RecoveryKitDialog'
import { thisMachineAPI } from '../../services/api'
import { toast } from 'react-hot-toast'

const { trackEventMock } = vi.hoisted(() => ({ trackEventMock: vi.fn() }))
vi.mock('../../utils/analytics', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../../utils/analytics')>()),
  trackEvent: trackEventMock,
}))
const tracked = (action: string) =>
  trackEventMock.mock.calls
    .filter(([c, a]) => c === 'This Machine' && a === action)
    .map(([, , p]) => p)

const kit = {
  code: 'ABCD-EFGH-JKMN-PQRS-TVWX-YZ01',
  filename: 'borg-ui-recovery-kit-box-2026-12-01.borgkit',
  kit_b64: btoa('{"format":"borgkit"}'),
  fingerprint: 'f'.repeat(64),
}

describe('RecoveryKitDialogView', () => {
  it('keeps download disabled until the code is confirmed saved', () => {
    const onDownload = vi.fn()
    renderWithProviders(
      <RecoveryKitDialogView
        open
        kit={kit}
        onRetry={vi.fn()}
        onDownload={onDownload}
        onClose={vi.fn()}
      />
    )
    expect(screen.getByTestId('recovery-code')).toHaveTextContent(kit.code)
    const download = screen.getByRole('button', { name: /Download recovery kit/ })
    expect(download).toBeDisabled()
    fireEvent.click(screen.getByLabelText('I saved the code somewhere off this machine'))
    expect(download).toBeEnabled()
    fireEvent.click(download)
    expect(onDownload).toHaveBeenCalledWith(kit)
  })

  it('offers a retry when the kit could not be made', () => {
    const onRetry = vi.fn()
    renderWithProviders(
      <RecoveryKitDialogView
        open
        error="Nope"
        onRetry={onRetry}
        onDownload={vi.fn()}
        onClose={vi.fn()}
      />
    )
    fireEvent.click(screen.getByRole('button', { name: 'Try again' }))
    expect(onRetry).toHaveBeenCalled()
    expect(screen.getByRole('button', { name: /Download recovery kit/ })).toBeDisabled()
  })
})

describe('RecoveryKitDialog', () => {
  beforeEach(() => {
    vi.restoreAllMocks()
    trackEventMock.mockClear()
    URL.createObjectURL = vi.fn(() => 'blob:kit')
    URL.revokeObjectURL = vi.fn()
  })

  it('saves the file under the API filename and records it', async () => {
    vi.spyOn(thisMachineAPI, 'createRecoveryKit').mockResolvedValue({ data: kit } as never)
    const saved = vi.spyOn(thisMachineAPI, 'recoveryKitSaved').mockResolvedValue({} as never)
    const names: string[] = []
    const click = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(function (
      this: HTMLAnchorElement
    ) {
      names.push(this.download)
    })
    const onClose = vi.fn()
    renderWithProviders(<RecoveryKitDialog open onClose={onClose} />)
    expect(await screen.findByTestId('recovery-code')).toHaveTextContent(kit.code)
    fireEvent.click(screen.getByLabelText('I saved the code somewhere off this machine'))
    fireEvent.click(screen.getByRole('button', { name: /Download recovery kit/ }))
    await waitFor(() => expect(saved).toHaveBeenCalledWith(kit.fingerprint))
    expect(click).toHaveBeenCalled()
    expect(names).toEqual([kit.filename])
    await waitFor(() => expect(onClose).toHaveBeenCalled())
    expect(tracked('Complete')).toEqual([{ operation: 'recovery_kit' }])
  })

  it('records nothing when closed without downloading', async () => {
    vi.spyOn(thisMachineAPI, 'createRecoveryKit').mockResolvedValue({ data: kit } as never)
    const saved = vi.spyOn(thisMachineAPI, 'recoveryKitSaved')
    const onClose = vi.fn()
    renderWithProviders(<RecoveryKitDialog open onClose={onClose} />)
    await screen.findByTestId('recovery-code')
    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }))
    expect(onClose).toHaveBeenCalled()
    expect(saved).not.toHaveBeenCalled()
  })

  it('says so when the download could not be recorded', async () => {
    vi.spyOn(thisMachineAPI, 'createRecoveryKit').mockResolvedValue({ data: kit } as never)
    vi.spyOn(thisMachineAPI, 'recoveryKitSaved').mockRejectedValue(new Error('offline'))
    vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {})
    const error = vi.spyOn(toast, 'error')
    const onClose = vi.fn()
    renderWithProviders(<RecoveryKitDialog open onClose={onClose} />)
    await screen.findByTestId('recovery-code')
    fireEvent.click(screen.getByLabelText('I saved the code somewhere off this machine'))
    fireEvent.click(screen.getByRole('button', { name: /Download recovery kit/ }))
    await waitFor(() =>
      expect(error).toHaveBeenCalledWith(expect.stringContaining("couldn't record"))
    )
    expect(tracked('Fail')).toEqual([
      { operation: 'recovery_kit', stage: 'record', error_class: 'unknown' },
    ])
    expect(onClose).not.toHaveBeenCalled()
  })

  it('does not claim a download when the file could not be saved', async () => {
    vi.spyOn(thisMachineAPI, 'createRecoveryKit').mockResolvedValue({
      data: { ...kit, kit_b64: '***not base64***' },
    } as never)
    const saved = vi.spyOn(thisMachineAPI, 'recoveryKitSaved')
    const error = vi.spyOn(toast, 'error')
    renderWithProviders(<RecoveryKitDialog open onClose={vi.fn()} />)
    await screen.findByTestId('recovery-code')
    fireEvent.click(screen.getByLabelText('I saved the code somewhere off this machine'))
    fireEvent.click(screen.getByRole('button', { name: /Download recovery kit/ }))
    await waitFor(() =>
      expect(error).toHaveBeenCalledWith("Couldn't save the kit file. Try again.")
    )
    expect(tracked('Fail')).toEqual([
      { operation: 'recovery_kit', stage: 'download', error_class: 'unknown' },
    ])
    expect(saved).not.toHaveBeenCalled()
  })
})
