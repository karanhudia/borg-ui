import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, render as renderUi, renderHook } from '@testing-library/react'
import { toast } from 'react-hot-toast'
import { useLastRestoreNotice } from './useLastRestoreNotice'

describe('useLastRestoreNotice', () => {
  beforeEach(() => {
    vi.restoreAllMocks()
    localStorage.clear()
  })

  it('says where the originals are when not everything went back', () => {
    const error = vi.spyOn(toast, 'error')
    renderHook(() =>
      useLastRestoreNotice({
        status: 'rolled_back',
        error: 'migration failed',
        at: '2026-12-01T10:00:00Z',
        recovery_error: '/data/.secret_key: busy',
        rollback_dir: '/data/restore-rollback/x',
      })
    )
    expect(error).toHaveBeenCalledTimes(1)
    const render = error.mock.calls[0][0] as (t: { id: string }) => React.ReactElement
    const { getByText, getByRole } = renderUi(render({ id: 'x' }))
    expect(getByText(/\/data\/restore-rollback\/x/)).toBeInTheDocument()
    // Not marked seen until closed: it comes back on the next visit.
    expect(localStorage.getItem('borg-ui.selfRestore.seen')).toBeNull()
    fireEvent.click(getByRole('button', { name: 'Close' }))
    expect(localStorage.getItem('borg-ui.selfRestore.seen')).toBe('2026-12-01T10:00:00Z')
  })

  it('shows each outcome once', () => {
    const success = vi.spyOn(toast, 'success')
    const last = {
      status: 'applied' as const,
      error: null,
      at: '2026-12-01T11:00:00Z',
      recovery_error: null,
      rollback_dir: null,
    }
    renderHook(() => useLastRestoreNotice(last))
    renderHook(() => useLastRestoreNotice(last))
    expect(success).toHaveBeenCalledTimes(1)
  })
})
