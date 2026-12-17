import type { Meta, StoryObj } from '@storybook/react-vite'
import { Box } from '@mui/material'
import RestoreCheckCoverage, { type RestoreCheckCoverageData } from './RestoreCheckCoverage'

const fleet: RestoreCheckCoverageData = {
  generated_at: '2026-05-20T08:30:00+00:00',
  window_days: 30,
  window_start: '2026-04-20T08:30:00+00:00',
  retention_days: 90,
  retention_shorter_than_window: false,
  summary: { total: 4, verified: 1, failing: 1, stale: 1, never_verified: 1 },
  repositories: [
    {
      repository_id: 1,
      repository_name: 'Accounting',
      repository_path: '/backups/accounting',
      status: 'failing',
      schedule: { cron_expression: '0 3 * * *', timezone: 'UTC', enabled: true, mode: 'canary' },
      next_run: '2026-05-21T03:00:00+00:00',
      last_verdict: {
        status: 'failed',
        completed_at: '2026-05-20T03:10:00+00:00',
        operation_id: 41,
        ran_on: 'agent',
        agent: 'accounting-nas',
      },
      last_passed_at: '2026-05-12T03:09:00+00:00',
      passed_30d: 7,
      failed_30d: 1,
    },
    {
      repository_id: 2,
      repository_name: 'Documents',
      repository_path: '/backups/documents',
      status: 'verified',
      schedule: {
        cron_expression: '30 2 * * 0',
        timezone: 'Europe/Berlin',
        enabled: true,
        mode: 'probe_paths',
      },
      next_run: '2026-05-24T00:30:00+00:00',
      last_verdict: {
        status: 'completed_with_warnings',
        completed_at: '2026-05-17T00:41:00+00:00',
        operation_id: 38,
        ran_on: 'host',
        agent: null,
      },
      last_passed_at: '2026-05-17T00:41:00+00:00',
      passed_30d: 4,
      failed_30d: 0,
    },
    {
      repository_id: 3,
      repository_name: 'Media',
      repository_path: '/backups/media',
      status: 'stale',
      schedule: {
        cron_expression: '0 4 1 * *',
        timezone: 'UTC',
        enabled: false,
        mode: 'full_archive',
      },
      next_run: null,
      last_verdict: null,
      last_passed_at: '2026-02-01T04:55:00+00:00',
      passed_30d: 0,
      failed_30d: 0,
    },
    {
      repository_id: 4,
      repository_name: 'Laptop',
      repository_path: '/backups/laptop',
      status: 'never_verified',
      schedule: null,
      next_run: null,
      last_verdict: null,
      last_passed_at: null,
      passed_30d: 0,
      failed_30d: 0,
    },
  ],
}

const shortRetention: RestoreCheckCoverageData = {
  ...fleet,
  retention_days: 14,
  retention_shorter_than_window: true,
}

const meta = {
  title: 'Components/RestoreCheckCoverage',
  component: RestoreCheckCoverage,
  parameters: { layout: 'fullscreen' },
} satisfies Meta<typeof RestoreCheckCoverage>

export default meta

type Story = StoryObj<typeof meta>

const frame = (data?: RestoreCheckCoverageData, loading = false) => (
  <Box sx={{ maxWidth: 1200, mx: 'auto', p: 3 }}>
    <RestoreCheckCoverage data={data} loading={loading} />
  </Box>
)

export const Fleet: Story = { render: () => frame(fleet) }

export const ShortRetention: Story = { render: () => frame(shortRetention) }

export const Loading: Story = { render: () => frame(undefined, true) }

export const FleetDark: Story = { globals: { theme: 'dark' }, render: () => frame(fleet) }

export const LoadFailed: Story = {
  render: () => (
    <Box sx={{ maxWidth: 1200, mx: 'auto', p: 3 }}>
      <RestoreCheckCoverage error onRetry={() => {}} />
    </Box>
  ),
}

export const LoadFailedDark: Story = { ...LoadFailed, globals: { theme: 'dark' } }

export const RefreshFailed: Story = {
  render: () => (
    <Box sx={{ maxWidth: 1200, mx: 'auto', p: 3 }}>
      <RestoreCheckCoverage data={fleet} error onRetry={() => {}} />
    </Box>
  ),
}

export const RefreshFailedDark: Story = { ...RefreshFailed, globals: { theme: 'dark' } }
