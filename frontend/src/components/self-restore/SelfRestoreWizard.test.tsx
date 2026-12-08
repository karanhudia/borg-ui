import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, screen, waitFor } from '@testing-library/react'
import { renderWithProviders } from '../../test/test-utils'
import { thisMachineAPI } from '../../services/api'
import SelfRestoreWizard from './SelfRestoreWizard'
import type { RestorableArchive } from './types'

const { trackEventMock } = vi.hoisted(() => ({ trackEventMock: vi.fn() }))
vi.mock('../../utils/analytics', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../../utils/analytics')>()),
  trackEvent: trackEventMock,
}))
const tracked = (category: string, action: string) =>
  trackEventMock.mock.calls.filter(([c, a]) => c === category && a === action).map(([, , p]) => p)

vi.mock('./waitForRestart', () => ({ waitForRestart: vi.fn(() => new Promise(() => {})) }))

const archive = (over: Partial<RestorableArchive>): RestorableArchive => ({
  repository_index: 0,
  archive: 'this-machine-1',
  created_at: '2026-12-01T10:00:00',
  borg_ui_version: '2.5.0',
  alembic_revision: 'r1',
  compatible: true,
  reason_key: null,
  reason_params: {},
  ...over,
})

function chooseKit() {
  const file = new File(['{}'], 'kit.borgkit')
  fireEvent.change(screen.getByTestId('kit-file'), { target: { files: [file] } })
}

describe('SelfRestoreWizard', () => {
  beforeEach(() => {
    vi.restoreAllMocks()
    trackEventMock.mockClear()
  })

  it('needs a kit and its code before Next', () => {
    renderWithProviders(<SelfRestoreWizard open onClose={vi.fn()} />)
    const next = screen.getByRole('button', { name: 'Next' })
    expect(next).toBeDisabled()
    chooseKit()
    expect(next).toBeDisabled()
    fireEvent.change(screen.getByLabelText('Recovery code'), { target: { value: 'ABCD' } })
    expect(next).toBeEnabled()
  })

  it('shows a wrong code as such', async () => {
    vi.spyOn(thisMachineAPI, 'inspectRestore').mockRejectedValue({
      response: { data: { detail: { key: 'backend.errors.thisMachine.kitCodeMismatch' } } },
    })
    renderWithProviders(<SelfRestoreWizard open onClose={vi.fn()} />)
    chooseKit()
    fireEvent.change(screen.getByLabelText('Recovery code'), { target: { value: 'ABCD' } })
    fireEvent.click(screen.getByRole('button', { name: 'Next' }))
    expect(await screen.findByRole('alert')).toHaveTextContent("That code doesn't open")
    expect(tracked('This Machine', 'Fail')).toEqual([
      {
        operation: 'restore_inspect',
        source: 'kit',
        error_class: 'unknown',
        error_key: 'thisMachine.kitCodeMismatch',
      },
    ])
  })

  it('counts a restore that was accepted, and a cancel as an abandon on its step', async () => {
    vi.spyOn(thisMachineAPI, 'inspectRestore').mockResolvedValue({ data: [archive({})] } as never)
    vi.spyOn(thisMachineAPI, 'restore').mockResolvedValue({} as never)
    const { unmount } = renderWithProviders(<SelfRestoreWizard open onClose={vi.fn()} />)
    await waitFor(() => expect(tracked('Wizard', 'View')).toHaveLength(1))
    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }))
    expect(tracked('Wizard', 'Cancel')).toEqual([
      { wizard: 'self_restore', source: 'kit', step: 'kit' },
    ])
    unmount()
    renderWithProviders(<SelfRestoreWizard open thisMachine onClose={vi.fn()} />)
    fireEvent.click(await screen.findByRole('button', { name: 'Next' }))
    fireEvent.click(screen.getByRole('button', { name: 'Restore and restart' }))
    await waitFor(() =>
      expect(tracked('This Machine', 'Complete')).toEqual([
        { operation: 'restore', source: 'this_machine' },
      ])
    )
  })

  it('cannot pick a snapshot from a newer Borg UI, and restores a compatible one', async () => {
    vi.spyOn(thisMachineAPI, 'inspectRestore').mockResolvedValue({
      data: [
        archive({
          archive: 'newer',
          compatible: false,
          reason_key: 'backend.errors.thisMachine.newerBackup',
          reason_params: { version: '9.0.0' },
          created_at: '2026-12-02T10:00:00',
        }),
        archive({}),
      ],
    } as never)
    const restore = vi.spyOn(thisMachineAPI, 'restore').mockResolvedValue({} as never)
    renderWithProviders(<SelfRestoreWizard open onClose={vi.fn()} />)
    chooseKit()
    fireEvent.change(screen.getByLabelText('Recovery code'), { target: { value: 'ABCD' } })
    fireEvent.click(screen.getByRole('button', { name: 'Next' }))
    const newer = await screen.findByRole('radio', { name: /Made by Borg UI 9\.0\.0/ })
    expect(newer).toBeDisabled()
    expect(screen.getByRole('radio', { name: /Made by Borg UI 2\.5\.0/ })).toHaveAttribute(
      'aria-checked',
      'true'
    )
    fireEvent.click(screen.getByRole('button', { name: 'Next' }))
    expect(screen.getByText(/including users and passwords/)).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Restore and restart' }))
    await waitFor(() => expect(restore).toHaveBeenCalled())
    const form = restore.mock.calls[0][0] as FormData
    expect(form.get('archive')).toBe('this-machine-1')
    expect(form.get('repository_index')).toBe('0')
    expect(form.get('code')).toBe('ABCD')
    expect(await screen.findByText('Restarting Borg UI')).toBeInTheDocument()
  })

  it('from the dashboard lists this machine right away', async () => {
    const inspect = vi
      .spyOn(thisMachineAPI, 'inspectRestore')
      .mockResolvedValue({ data: [archive({})] } as never)
    renderWithProviders(<SelfRestoreWizard open thisMachine onClose={vi.fn()} />)
    expect(
      await screen.findByRole('radio', { name: /Made by Borg UI 2\.5\.0/ })
    ).toBeInTheDocument()
    expect((inspect.mock.calls[0][0] as FormData).get('this_machine')).toBe('true')
    expect(screen.queryByText('Choose kit file')).not.toBeInTheDocument()
  })

  it('from the dashboard shows why nothing could be listed', async () => {
    vi.spyOn(thisMachineAPI, 'inspectRestore').mockRejectedValue({
      response: {
        data: {
          detail: {
            key: 'backend.errors.thisMachine.restoreUnreachable',
            params: { error: 'Repository does not exist.' },
          },
        },
      },
    })
    renderWithProviders(<SelfRestoreWizard open thisMachine onClose={vi.fn()} />)
    expect(await screen.findByRole('alert')).toHaveTextContent('Repository does not exist.')
    expect(screen.queryByText(/No snapshot in this repository/)).not.toBeInTheDocument()
  })

  it('restores from the source that produced the list, and cannot be cancelled mid-restore', async () => {
    let answer: (value: unknown) => void = () => {}
    vi.spyOn(thisMachineAPI, 'inspectRestore').mockReturnValue(
      new Promise((resolve) => (answer = resolve)) as never
    )
    const restore = vi
      .spyOn(thisMachineAPI, 'restore')
      .mockReturnValue(new Promise(() => {}) as never)
    renderWithProviders(<SelfRestoreWizard open onClose={vi.fn()} />)
    chooseKit()
    fireEvent.change(screen.getByLabelText('Recovery code'), { target: { value: 'FIRST' } })
    fireEvent.click(screen.getByRole('button', { name: 'Next' }))
    // Typed while the first code was being checked.
    fireEvent.change(screen.getByLabelText('Recovery code'), { target: { value: 'SECOND' } })
    answer({ data: [archive({})] })
    await screen.findByRole('radio', { name: /Made by Borg UI 2\.5\.0/ })
    fireEvent.click(screen.getByRole('button', { name: 'Next' }))
    fireEvent.click(screen.getByRole('button', { name: 'Restore and restart' }))
    await waitFor(() => expect(restore).toHaveBeenCalled())
    expect((restore.mock.calls[0][0] as FormData).get('code')).toBe('FIRST')
    expect(screen.getByRole('button', { name: 'Cancel' })).toBeDisabled()
  })
})
