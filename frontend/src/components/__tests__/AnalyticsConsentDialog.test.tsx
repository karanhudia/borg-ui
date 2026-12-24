import { describe, it, expect, vi, beforeEach } from 'vitest'
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import AnalyticsConsentDialog from '../AnalyticsConsentDialog'
import { settingsAPI } from '../../services/api'
import { resetOptOutCache, trackConsentResponse } from '../../utils/analytics'
import { AxiosResponse } from 'axios'

vi.mock('../../services/api', () => ({
  settingsAPI: {
    updatePreferences: vi.fn(),
  },
}))

vi.mock('../../utils/analytics', async () => {
  const actual =
    await vi.importActual<typeof import('../../utils/analytics')>('../../utils/analytics')

  return {
    ...actual,
    resetOptOutCache: vi.fn(),
    trackConsentResponse: vi.fn(),
  }
})

describe('AnalyticsConsentDialog', () => {
  const mockOnClose = vi.fn()

  beforeEach(() => {
    mockOnClose.mockClear()
    vi.mocked(settingsAPI.updatePreferences).mockReset()
    vi.mocked(resetOptOutCache).mockClear()
    vi.mocked(trackConsentResponse).mockClear()
  })

  describe('Rendering', () => {
    it('renders the title', () => {
      render(<AnalyticsConsentDialog open onClose={mockOnClose} />)
      expect(screen.getByText('Help Improve Borg UI')).toBeInTheDocument()
    })

    it('says error reports are sent before an answer and stop on No thanks', () => {
      render(<AnalyticsConsentDialog open onClose={mockOnClose} />)
      expect(
        screen.getByText(/They start before you answer and stop if you choose No thanks/)
      ).toBeInTheDocument()
      expect(screen.getByText(/Only sent if you choose Allow analytics/)).toBeInTheDocument()
    })

    it('needs an answer: Escape does not close it and there is no other way out', async () => {
      const user = userEvent.setup()
      render(<AnalyticsConsentDialog open onClose={mockOnClose} />)
      await user.keyboard('{Escape}')
      expect(screen.getByRole('dialog', { name: 'Help Improve Borg UI' })).toBeInTheDocument()
      expect(screen.getAllByRole('button')).toHaveLength(2)
      expect(mockOnClose).not.toHaveBeenCalled()
    })

    it('renders privacy assurance text', () => {
      render(<AnalyticsConsentDialog open onClose={mockOnClose} />)
      expect(
        screen.getByText(/We never collect backup contents, passwords or IP addresses/)
      ).toBeInTheDocument()
    })

    it('does not link to the retired public analytics dashboard', () => {
      render(<AnalyticsConsentDialog open onClose={mockOnClose} />)
      expect(screen.queryByRole('link')).not.toBeInTheDocument()
    })

    it('offers two choices and no pre-set switch', () => {
      render(<AnalyticsConsentDialog open onClose={mockOnClose} />)
      expect(screen.getByRole('button', { name: 'Allow analytics' })).toBeInTheDocument()
      expect(screen.getByRole('button', { name: 'No thanks' })).toBeInTheDocument()
      expect(screen.queryByRole('switch')).not.toBeInTheDocument()
      expect(screen.queryByRole('checkbox')).not.toBeInTheDocument()
    })

    it('renders settings note', () => {
      render(<AnalyticsConsentDialog open onClose={mockOnClose} />)
      expect(screen.getByText(/You can change this anytime in Settings/)).toBeInTheDocument()
    })

    it('records nothing until a button is pressed', () => {
      render(<AnalyticsConsentDialog open onClose={mockOnClose} />)
      expect(trackConsentResponse).not.toHaveBeenCalled()
      expect(settingsAPI.updatePreferences).not.toHaveBeenCalled()
      expect(mockOnClose).not.toHaveBeenCalled()
    })
  })

  describe.each([
    ['Allow analytics', true],
    ['No thanks', false],
  ])('Pressing %s', (label, accepted) => {
    beforeEach(() => {
      vi.mocked(settingsAPI.updatePreferences).mockResolvedValue({} as AxiosResponse)
      vi.mocked(resetOptOutCache).mockResolvedValue(undefined)
    })

    it('tracks the answer, saves it, reloads the preference and closes', async () => {
      const user = userEvent.setup()
      render(<AnalyticsConsentDialog open onClose={mockOnClose} />)

      await user.click(screen.getByRole('button', { name: label }))

      await waitFor(() => expect(mockOnClose).toHaveBeenCalledTimes(1))
      expect(trackConsentResponse).toHaveBeenCalledWith(accepted)
      expect(settingsAPI.updatePreferences).toHaveBeenCalledWith({
        analytics_enabled: accepted,
        analytics_consent_given: true,
        only_if_unanswered: accepted,
      })
      expect(resetOptOutCache).toHaveBeenCalled()
    })

    it('closes once the answer is saved, even if the preference reload hangs', async () => {
      vi.mocked(resetOptOutCache).mockReturnValue(new Promise(() => {}))
      const user = userEvent.setup()
      render(<AnalyticsConsentDialog open onClose={mockOnClose} />)

      await user.click(screen.getByRole('button', { name: label }))

      await waitFor(() => expect(mockOnClose).toHaveBeenCalledTimes(1))
    })

    it('shows saving on the pressed button and disables both', async () => {
      vi.mocked(settingsAPI.updatePreferences).mockImplementation(() => new Promise(() => {}))
      const user = userEvent.setup()
      render(<AnalyticsConsentDialog open onClose={mockOnClose} />)

      await user.click(screen.getByRole('button', { name: label }))

      await waitFor(() => {
        expect(screen.getByRole('button', { name: 'Saving...' })).toBeDisabled()
      })
      const other = accepted ? 'No thanks' : 'Allow analytics'
      expect(screen.getByRole('button', { name: other })).toBeDisabled()
    })
  })

  describe('Error handling', () => {
    it('stays open with an error and lets the user retry when the save fails', async () => {
      const consoleSpy = vi.spyOn(console, 'error').mockImplementation(() => {})
      vi.mocked(settingsAPI.updatePreferences).mockRejectedValueOnce(new Error('API Error'))
      const user = userEvent.setup()
      render(<AnalyticsConsentDialog open onClose={mockOnClose} />)

      await user.click(screen.getByRole('button', { name: 'Allow analytics' }))

      expect(await screen.findByRole('alert')).toHaveTextContent(
        'Your choice could not be saved. Please try again.'
      )
      expect(mockOnClose).not.toHaveBeenCalled()
      expect(screen.getByRole('button', { name: 'Allow analytics' })).toBeEnabled()

      await user.click(screen.getByRole('button', { name: 'Allow analytics' }))

      await waitFor(() => {
        expect(mockOnClose).toHaveBeenCalledTimes(1)
      })
      expect(screen.queryByRole('alert')).toBeNull()
      // The retry saves the same answer without counting it a second time.
      expect(trackConsentResponse).toHaveBeenCalledTimes(1)

      consoleSpy.mockRestore()
    })

    it('can be put off when the save fails, so nobody is locked out', async () => {
      const consoleSpy = vi.spyOn(console, 'error').mockImplementation(() => {})
      vi.mocked(settingsAPI.updatePreferences).mockRejectedValue(new Error('API Error'))
      const user = userEvent.setup()
      render(<AnalyticsConsentDialog open onClose={mockOnClose} />)

      await user.click(screen.getByRole('button', { name: 'No thanks' }))
      await user.click(await screen.findByRole('button', { name: 'Ask me later' }))

      expect(mockOnClose).toHaveBeenCalledTimes(1)
      consoleSpy.mockRestore()
    })

    it('offers a way out of a stalled save without unlocking the other answer', async () => {
      vi.useFakeTimers()
      try {
        vi.mocked(settingsAPI.updatePreferences).mockReturnValue(new Promise(() => {}))
        render(<AnalyticsConsentDialog open onClose={mockOnClose} />)

        fireEvent.click(screen.getByRole('button', { name: 'Allow analytics' }))
        expect(screen.queryByRole('button', { name: 'Ask me later' })).toBeNull()
        act(() => vi.advanceTimersByTime(10_000))

        // The save may still land, so it is not reported as failed and a No cannot race it.
        expect(screen.queryByRole('alert')).toBeNull()
        expect(screen.getByRole('button', { name: 'No thanks' })).toBeDisabled()
        fireEvent.click(screen.getByRole('button', { name: 'Ask me later' }))
        expect(mockOnClose).toHaveBeenCalledTimes(1)
      } finally {
        vi.useRealTimers()
      }
    })

    it('logs error when API fails', async () => {
      const consoleSpy = vi.spyOn(console, 'error').mockImplementation(() => {})
      vi.mocked(settingsAPI.updatePreferences).mockRejectedValue(new Error('API Error'))
      const user = userEvent.setup()
      render(<AnalyticsConsentDialog open onClose={mockOnClose} />)

      await user.click(screen.getByRole('button', { name: 'Allow analytics' }))

      await waitFor(() => {
        expect(consoleSpy).toHaveBeenCalledWith(
          'Failed to save analytics preference:',
          expect.any(Error)
        )
      })

      consoleSpy.mockRestore()
    })
  })
})
