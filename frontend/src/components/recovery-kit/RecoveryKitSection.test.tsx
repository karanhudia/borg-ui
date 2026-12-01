import { afterEach, describe, expect, it, vi } from 'vitest'
import { screen } from '@testing-library/react'
import { renderWithProviders } from '../../test/test-utils'
import { RecoveryKitSection } from './RecoveryKitSection'

describe('RecoveryKitSection', () => {
  afterEach(() => vi.useRealTimers())

  it('never says a kit saved after the page opened is in the future', () => {
    vi.useFakeTimers({ toFake: ['Date'] })
    vi.setSystemTime(new Date(Date.UTC(2026, 11, 1, 12, 0)))
    const { rerender } = renderWithProviders(
      <RecoveryKitSection downloadedAt={null} current={false} />
    )
    // Saved five minutes after the page opened.
    rerender(<RecoveryKitSection downloadedAt="2026-12-01T12:05:00Z" current />)
    expect(screen.getByText(/Last saved .* ago/)).toBeInTheDocument()
    expect(screen.queryByText(/Last saved in /)).not.toBeInTheDocument()
  })

  it('says when no kit was saved', () => {
    renderWithProviders(<RecoveryKitSection downloadedAt={null} current={false} />)
    expect(screen.getByText('No recovery kit saved yet.')).toBeInTheDocument()
  })
})
