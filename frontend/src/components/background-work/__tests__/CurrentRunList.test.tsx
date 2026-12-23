import { describe, it, expect, vi } from 'vitest'
import { render, screen, fireEvent, waitFor, within } from '@testing-library/react'
import CurrentRunList from '../CurrentRunList'
import { op } from '../storyFixtures'

const running = op({
  id: 7,
  kind: 'check',
  category: 'maintenance',
  status: 'running',
  cancellable: true,
})

async function requestCancel(onCancel = vi.fn().mockResolvedValue({})) {
  const view = render(<CurrentRunList operations={[running]} canCancel onCancel={onCancel} />)
  fireEvent.click(screen.getByRole('button', { name: /cancel check/i }))
  fireEvent.click(
    within(screen.getByRole('dialog')).getByRole('button', { name: 'Cancel operation' })
  )
  return { view, onCancel }
}

describe('CurrentRunList', () => {
  it('offers Cancel only where the server and the role allow it', () => {
    const { rerender } = render(
      <CurrentRunList
        operations={[
          op({ id: 1, kind: 'history_index', status: 'running', cancellable: false }),
          op({ id: 2, kind: 'stats', status: 'queued', cancellable: true }),
          op({ id: 3, kind: 'stats', status: 'completed', cancellable: false }),
        ]}
        canCancel
        onCancel={vi.fn()}
      />
    )
    expect(screen.getAllByRole('button', { name: /^cancel /i })).toHaveLength(1)
    rerender(
      <CurrentRunList
        operations={[op({ id: 2, kind: 'stats', status: 'queued', cancellable: true })]}
        canCancel={false}
        onCancel={vi.fn()}
      />
    )
    expect(screen.queryByRole('button', { name: /^cancel /i })).toBeNull()
  })

  it('reads "Cancellation requested" until the operation leaves running', async () => {
    const { view, onCancel } = await requestCancel()
    expect(onCancel).toHaveBeenCalledWith(running)
    await screen.findByText('Cancellation requested')
    expect(screen.queryByRole('button', { name: /cancel check/i })).toBeNull()

    view.rerender(
      <CurrentRunList
        operations={[{ ...running, status: 'cancelled', cancellable: false }]}
        canCancel
        onCancel={onCancel}
      />
    )
    expect(screen.queryByText('Cancellation requested')).toBeNull()
    expect(screen.getByText('Cancelled')).toBeInTheDocument()
  })

  it('shows the verdict of a run that finished before the cancel took effect', async () => {
    // The race at the finish line: the cancel was accepted, but the
    // executor's last look came first and the run completed. The row must
    // not keep claiming a cancellation is pending.
    const { view, onCancel } = await requestCancel()
    await screen.findByText('Cancellation requested')
    view.rerender(
      <CurrentRunList
        operations={[{ ...running, status: 'completed', cancellable: false }]}
        canCancel
        onCancel={onCancel}
      />
    )
    expect(screen.queryByText('Cancellation requested')).toBeNull()
    expect(screen.getByText('Completed')).toBeInTheDocument()
  })

  it('closes the prompt with the server message on a 409', async () => {
    const conflict = Object.assign(new Error('409'), {
      isAxiosError: true,
      response: {
        status: 409,
        data: { detail: { key: 'backend.errors.operations.alreadyFinished' } },
      },
    })
    await requestCancel(vi.fn().mockRejectedValue(conflict))
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
    expect(await screen.findByText('This operation already finished.')).toBeInTheDocument()
    expect(screen.queryByText('Cancellation requested')).toBeNull()
  })

  it('keeps a cancel the server already accepted after the list remounts', () => {
    render(
      <CurrentRunList
        operations={[{ ...running, cancel_requested: true }]}
        canCancel
        onCancel={vi.fn()}
      />
    )
    expect(screen.getByText('Cancellation requested')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /cancel check/i })).toBeNull()
  })

  it('words the prompt for the status the operation has now', () => {
    const queued = { ...running, status: 'queued' as const }
    const props = { canCancel: true, onCancel: vi.fn() }
    const { rerender } = render(<CurrentRunList operations={[queued]} {...props} />)
    fireEvent.click(screen.getByRole('button', { name: /cancel check/i }))
    expect(screen.getByRole('dialog')).toHaveTextContent(/queue/i)
    rerender(<CurrentRunList operations={[running]} {...props} />)
    expect(screen.getByRole('dialog')).not.toHaveTextContent(/queue/i)
    rerender(<CurrentRunList operations={[{ ...running, status: 'completed' }]} {...props} />)
    return waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
  })
})
