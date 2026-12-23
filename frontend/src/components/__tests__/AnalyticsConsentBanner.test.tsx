import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import AnalyticsConsentBanner from '../AnalyticsConsentBanner'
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

describe('AnalyticsConsentBanner', () => {
  const mockOnConsentGiven = vi.fn()

  beforeEach(() => {
    mockOnConsentGiven.mockClear()
    vi.mocked(settingsAPI.updatePreferences).mockReset()
    vi.mocked(resetOptOutCache).mockClear()
    vi.mocked(trackConsentResponse).mockClear()
  })

  describe('Rendering', () => {
    it('renders banner title', () => {
      render(<AnalyticsConsentBanner onConsentGiven={mockOnConsentGiven} />)
      expect(screen.getByText('Help Improve Borg UI')).toBeInTheDocument()
    })

    it('renders description text', () => {
      render(<AnalyticsConsentBanner onConsentGiven={mockOnConsentGiven} />)
      expect(screen.getByText(/We collect usage data and error reports/)).toBeInTheDocument()
    })

    it('renders privacy assurance text', () => {
      render(<AnalyticsConsentBanner onConsentGiven={mockOnConsentGiven} />)
      expect(
        screen.getByText(/We never collect backup contents, passwords or IP addresses/)
      ).toBeInTheDocument()
    })

    it('does not link to the retired public analytics dashboard', () => {
      render(<AnalyticsConsentBanner onConsentGiven={mockOnConsentGiven} />)
      expect(screen.queryByRole('link')).not.toBeInTheDocument()
    })

    it('offers two choices and no pre-set switch', () => {
      render(<AnalyticsConsentBanner onConsentGiven={mockOnConsentGiven} />)
      expect(screen.getByRole('button', { name: 'Allow analytics' })).toBeInTheDocument()
      expect(screen.getByRole('button', { name: 'No thanks' })).toBeInTheDocument()
      expect(screen.queryByRole('switch')).not.toBeInTheDocument()
      expect(screen.queryByRole('checkbox')).not.toBeInTheDocument()
    })

    it('renders settings note', () => {
      render(<AnalyticsConsentBanner onConsentGiven={mockOnConsentGiven} />)
      expect(screen.getByText(/You can change this anytime in Settings/)).toBeInTheDocument()
    })

    it('records nothing until a button is pressed', () => {
      render(<AnalyticsConsentBanner onConsentGiven={mockOnConsentGiven} />)
      expect(trackConsentResponse).not.toHaveBeenCalled()
      expect(settingsAPI.updatePreferences).not.toHaveBeenCalled()
      expect(mockOnConsentGiven).not.toHaveBeenCalled()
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
      render(<AnalyticsConsentBanner onConsentGiven={mockOnConsentGiven} />)

      await user.click(screen.getByRole('button', { name: label }))

      await waitFor(() => expect(mockOnConsentGiven).toHaveBeenCalledTimes(1))
      expect(trackConsentResponse).toHaveBeenCalledWith(accepted)
      expect(settingsAPI.updatePreferences).toHaveBeenCalledWith({
        analytics_enabled: accepted,
        analytics_consent_given: true,
      })
      expect(resetOptOutCache).toHaveBeenCalled()
    })

    it('shows saving on the pressed button and disables both', async () => {
      vi.mocked(settingsAPI.updatePreferences).mockImplementation(() => new Promise(() => {}))
      const user = userEvent.setup()
      render(<AnalyticsConsentBanner onConsentGiven={mockOnConsentGiven} />)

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
      render(<AnalyticsConsentBanner onConsentGiven={mockOnConsentGiven} />)

      await user.click(screen.getByRole('button', { name: 'Allow analytics' }))

      expect(await screen.findByRole('alert')).toHaveTextContent(
        'Your choice could not be saved. Please try again.'
      )
      expect(mockOnConsentGiven).not.toHaveBeenCalled()
      expect(screen.getByRole('button', { name: 'Allow analytics' })).toBeEnabled()

      await user.click(screen.getByRole('button', { name: 'Allow analytics' }))

      await waitFor(() => {
        expect(mockOnConsentGiven).toHaveBeenCalledTimes(1)
      })
      expect(screen.queryByRole('alert')).toBeNull()
      // The retry saves the same answer without counting it a second time.
      expect(trackConsentResponse).toHaveBeenCalledTimes(1)

      consoleSpy.mockRestore()
    })

    it('logs error when API fails', async () => {
      const consoleSpy = vi.spyOn(console, 'error').mockImplementation(() => {})
      vi.mocked(settingsAPI.updatePreferences).mockRejectedValue(new Error('API Error'))
      const user = userEvent.setup()
      render(<AnalyticsConsentBanner onConsentGiven={mockOnConsentGiven} />)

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
