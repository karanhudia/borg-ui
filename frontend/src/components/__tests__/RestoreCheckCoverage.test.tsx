import { describe, expect, it, vi } from 'vitest'
import { fireEvent } from '@testing-library/react'
import { renderWithProviders, screen } from '../../test/test-utils'
import RestoreCheckCoverage, { type RestoreCheckCoverageData } from '../RestoreCheckCoverage'

const data: RestoreCheckCoverageData = {
  generated_at: '2026-05-20T08:30:00+00:00',
  window_days: 30,
  window_start: '2026-04-20T08:30:00+00:00',
  retention_days: 14,
  retention_shorter_than_window: true,
  summary: { total: 2, verified: 1, failing: 1, stale: 0, never_verified: 0 },
  repositories: [
    {
      repository_id: 1,
      repository_name: 'Docs',
      repository_path: '/backups/docs',
      status: 'verified',
      schedule: { cron_expression: '0 3 * * *', timezone: 'UTC', enabled: false, mode: 'canary' },
      next_run: null,
      last_verdict: {
        status: 'completed',
        completed_at: '2026-05-19T03:10:00+00:00',
        operation_id: 4,
        ran_on: 'agent',
        agent: 'docs-nas',
      },
      last_passed_at: '2026-05-19T03:10:00+00:00',
      passed_30d: 4,
      failed_30d: 0,
    },
    {
      repository_id: 2,
      repository_name: 'Ledger',
      repository_path: '/backups/ledger',
      status: 'failing',
      schedule: null,
      next_run: null,
      last_verdict: {
        status: 'failed',
        completed_at: '2026-05-20T05:30:00+00:00',
        operation_id: 9,
        ran_on: 'host',
        agent: null,
      },
      last_passed_at: null,
      passed_30d: 0,
      failed_30d: 2,
    },
  ],
}

describe('RestoreCheckCoverage', () => {
  it('shows the summary, each row and the retention note', () => {
    renderWithProviders(<RestoreCheckCoverage data={data} />)

    expect(screen.getByText('1 of 2 repositories verified in the last 30 days')).toBeInTheDocument()
    expect(screen.getByText('Failing: 1')).toBeInTheDocument()
    expect(screen.getAllByText('Docs').length).toBeGreaterThan(0)
    expect(screen.getAllByText('Verified').length).toBeGreaterThan(0)
    expect(screen.getAllByText('Paused').length).toBeGreaterThan(0)
    expect(screen.getAllByText('Not scheduled').length).toBeGreaterThan(0)
    expect(screen.getAllByText('0 passed, 2 failed').length).toBeGreaterThan(0)
    expect(screen.getByText(/Job history is kept 14 days/)).toBeInTheDocument()
    // spec phase 5: where each last verdict ran
    expect(screen.getAllByText('Agent: docs-nas').length).toBeGreaterThan(0)
    expect(screen.getAllByText('Borg UI host').length).toBeGreaterThan(0)
  })

  it('shows the empty state without repositories', () => {
    renderWithProviders(
      <RestoreCheckCoverage
        data={{
          ...data,
          retention_shorter_than_window: false,
          summary: { ...data.summary, total: 0 },
          repositories: [],
        }}
      />
    )
    expect(screen.getByText('No repositories')).toBeInTheDocument()
  })

  it('shows a failed request with a retry instead of the empty state', () => {
    const onRetry = vi.fn()
    renderWithProviders(<RestoreCheckCoverage error onRetry={onRetry} />)

    expect(screen.getByText('Could not load restore-check coverage.')).toBeInTheDocument()
    expect(screen.queryByText('No repositories')).not.toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }))
    expect(onRetry).toHaveBeenCalled()
  })

  it('keeps the last results and says a refresh failed', () => {
    renderWithProviders(<RestoreCheckCoverage data={data} error onRetry={() => {}} />)

    expect(
      screen.getByText('Could not refresh restore-check coverage. Showing the last loaded results.')
    ).toBeInTheDocument()
    expect(screen.getAllByText('Docs').length).toBeGreaterThan(0)
  })
})
