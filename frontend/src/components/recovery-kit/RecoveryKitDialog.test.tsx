import { describe, expect, it, vi, beforeEach } from 'vitest'
import { fireEvent, screen, waitFor } from '@testing-library/react'
import { renderWithProviders } from '../../test/test-utils'
import RecoveryKitDialog, { RecoveryKitDialogView } from './RecoveryKitDialog'
import { changesKitSecrets } from './changesKitSecrets'
import { thisMachineAPI } from '../../services/api'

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
})

describe('changesKitSecrets', () => {
  const repo = { path: '/local/var/backups/borg-ui', connection_id: null }
  it.each([
    [{ path: repo.path, passphrase: '' }, false],
    [{ path: repo.path, passphrase: '  ', connection_id: null }, false],
    [{ passphrase: 'new' }, true],
    [{ path: '/elsewhere' }, true],
    [{ connection_id: 3 }, true],
  ])('%o -> %s', (data, expected) => {
    expect(changesKitSecrets(repo, data)).toBe(expected)
  })
})
