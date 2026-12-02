import { screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { describe, expect, it, vi } from 'vitest'
import { renderWithProviders } from '../../../test/test-utils'
import WizardStepRepositoryPerformance, {
  type RepositoryPerformanceStepData,
} from '../WizardStepRepositoryPerformance'

const data: RepositoryPerformanceStepData = {
  compression: 'lz4',
  remotePath: '',
  customFlags: '',
  uploadRatelimitMb: '',
  indexMode: 'full',
  historyIndexExcludes: [],
}

const renderStep = (props = {}) =>
  renderWithProviders(
    <WizardStepRepositoryPerformance
      repositoryMode="full"
      data={data}
      onChange={vi.fn()}
      {...props}
    />
  )

describe('WizardStepRepositoryPerformance', () => {
  it('renders upload speed limit as an optional MB/s field', () => {
    renderStep({ data: { ...data, uploadRatelimitMb: '1.5' } })

    expect(screen.getByLabelText(/Upload speed limit/i)).toHaveValue(1.5)
    expect(screen.getByText(/MB\/s/i)).toBeInTheDocument()
  })

  it('emits upload speed limit edits', async () => {
    const user = userEvent.setup()
    const onChange = vi.fn()
    renderStep({ onChange })

    await user.type(screen.getByLabelText(/Upload speed limit/i), '2')

    expect(onChange).toHaveBeenCalledWith({ uploadRatelimitMb: '2' })
  })

  it('disables the upload speed limit for Borg 2, which has none', () => {
    renderStep({ borgVersion: 2, data: { ...data, uploadRatelimitMb: '1.5' } })

    const field = screen.getByLabelText(/Upload speed limit/i)
    expect(field).toBeDisabled()
    expect(field).toHaveValue(null)
    expect(screen.getByText(/Borg 2 has no upload limit/i)).toBeInTheDocument()
  })

  it('keeps the upload speed limit for Borg 2 behind rclone, applied by rclone', () => {
    renderStep({
      borgVersion: 2,
      repositoryPath: 'rclone:b2-offsite:borg/archive',
      data: { ...data, uploadRatelimitMb: '1.5' },
    })

    const field = screen.getByLabelText(/Upload speed limit/i)
    expect(field).not.toBeDisabled()
    expect(field).toHaveValue(1.5)
    expect(screen.getByText(/rclone's bandwidth limit/i)).toBeInTheDocument()
  })

  it('folds the expert options away until something in them is set', async () => {
    const user = userEvent.setup()
    renderStep()

    const summary = screen.getByRole('button', { name: /Expert options/i })
    expect(summary).toHaveAttribute('aria-expanded', 'false')
    await user.click(summary)
    expect(summary).toHaveAttribute('aria-expanded', 'true')
    expect(screen.getByLabelText(/Remote Borg Path/i)).toBeVisible()
    // indexing is decided for a repository that exists
    expect(screen.queryByText('Background indexing')).not.toBeInTheDocument()
  })

  it('opens the expert options on an edit that uses them, with indexing', () => {
    renderStep({ repositoryId: 7, data: { ...data, customFlags: '--stats' } })

    expect(screen.getByRole('button', { name: /Expert options/i })).toHaveAttribute(
      'aria-expanded',
      'true'
    )
    expect(screen.getByLabelText(/Custom Flags/i)).toHaveValue('--stats')
    expect(screen.getAllByText('Background indexing').length).toBeGreaterThan(0)
  })

  it('leaves out what an observe-only repository never uses', () => {
    renderStep({ repositoryMode: 'observe' })

    expect(screen.queryByLabelText(/Upload speed limit/i)).not.toBeInTheDocument()
    expect(screen.queryByLabelText(/Custom Flags/i)).not.toBeInTheDocument()
    expect(screen.getByLabelText(/Remote Borg Path/i)).toBeInTheDocument()
  })
})
