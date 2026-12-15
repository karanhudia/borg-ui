import type { Meta, StoryObj } from '@storybook/react-vite'
import { Box } from '@mui/material'
import ActiveBackupPlanRunCard from './ActiveBackupPlanRunCard'
import type { BackupPlan, BackupPlanRun } from '../types'

const plan: BackupPlan = {
  id: 44,
  name: 'Nightly accounting backup',
  enabled: true,
  source_type: 'local',
  source_directories: ['/srv/accounting'],
  exclude_patterns: ['*.tmp'],
  archive_name_template: '{hostname}-{now}',
  compression: 'zstd',
  repository_run_mode: 'series',
  max_parallel_repositories: 1,
  failure_behavior: 'stop',
  schedule_enabled: true,
  timezone: 'America/New_York',
  repository_count: 1,
}

// An in-flight run in its POST-backup phase: the borg job has finished (so it
// carries no current file), and a post-backup agent hook is streaming its latest
// line. The activity ticker must show the live hook line, not a stale backup file.
const runWithLiveHook: BackupPlanRun = {
  id: 352,
  backup_plan_id: plan.id,
  trigger: 'manual',
  status: 'running',
  started_at: '2026-05-23T02:00:00Z',
  created_at: '2026-05-23T02:00:00Z',
  repositories: [
    {
      id: 421,
      repository_id: 31,
      status: 'completed',
      repository: {
        id: 31,
        name: 'Accounting repository',
        path: '/backups/accounting',
        borg_version: 2,
      },
      backup_job: {
        id: 911,
        repository_id: 31,
        repository: '/backups/accounting',
        type: 'backup',
        status: 'completed',
        started_at: '2026-05-23T02:01:00Z',
        completed_at: '2026-05-23T02:06:00Z',
        has_logs: true,
        execution_mode: 'agent',
        // No progress_details → getCurrentFile() returns null.
      },
    },
  ],
  script_executions: [
    {
      id: 5,
      script_id: null,
      script_name: 'sync-offsite',
      hook_type: 'post-backup',
      status: 'running',
      started_at: '2026-05-23T02:06:10Z',
      has_logs: true,
      current_line: 'rsync: transferring invoices-2026-05.tar.gz (4,812 files)',
    },
  ],
}

// Contrast: the borg job itself is running and reporting its current file — the
// activity ticker shows that file (no hook is running).
const runWithBackupInProgress: BackupPlanRun = {
  ...runWithLiveHook,
  id: 353,
  repositories: [
    {
      id: 422,
      repository_id: 31,
      status: 'running',
      repository: {
        id: 31,
        name: 'Accounting repository',
        path: '/backups/accounting',
        borg_version: 2,
      },
      backup_job: {
        id: 912,
        repository_id: 31,
        repository: '/backups/accounting',
        type: 'backup',
        status: 'running',
        started_at: '2026-05-23T02:01:00Z',
        has_logs: true,
        execution_mode: 'agent',
        progress_details: {
          original_size: 8_100_000_000,
          nfiles: 12_004,
          current_file: '/srv/accounting/ledgers/2026/invoices-2026-05.sqlite',
        },
      },
    },
  ],
  script_executions: [],
}

// Borg reported the total expected size, so the progress row renders: the
// percentage on the left and "Total Source Size: <formatted bytes>" on the right.
const runWithKnownTotal: BackupPlanRun = {
  ...runWithBackupInProgress,
  id: 354,
  repositories: [
    {
      ...runWithBackupInProgress.repositories[0],
      backup_job: {
        ...runWithBackupInProgress.repositories[0].backup_job!,
        progress_details: {
          original_size: 148_707_246_080,
          total_expected_size: 232_000_000_000,
          nfiles: 12_004,
          current_file: '/srv/accounting/ledgers/2026/invoices-2026-05.sqlite',
        },
      },
    },
  ],
}

// One repository with a total next to an agent repository without one: only
// the first counts toward the percentage (50.0 %), the agent's bytes do not.
const runWithMixedTotals: BackupPlanRun = {
  ...runWithKnownTotal,
  id: 355,
  repositories: [
    {
      ...runWithKnownTotal.repositories[0],
      backup_job: {
        ...runWithKnownTotal.repositories[0].backup_job!,
        execution_mode: 'local',
        progress_details: {
          original_size: 116_000_000_000,
          total_expected_size: 232_000_000_000,
          nfiles: 12_004,
          current_file: '/srv/accounting/ledgers/2026/invoices-2026-05.sqlite',
        },
      },
    },
    {
      ...runWithKnownTotal.repositories[0],
      id: 423,
      repository_id: 32,
      repository: {
        id: 32,
        name: 'Offsite repository',
        path: '/backups/offsite',
        borg_version: 2,
      },
      backup_job: {
        ...runWithKnownTotal.repositories[0].backup_job!,
        id: 913,
        repository_id: 32,
        repository: '/backups/offsite',
        progress: null,
        progress_details: {
          original_size: 90_000_000_000,
          nfiles: 9_310,
          current_file: '/srv/accounting/archive/2025.tar',
        },
      },
    },
  ],
}

const meta = {
  title: 'Components/ActiveBackupPlanRunCard',
  component: ActiveBackupPlanRunCard,
  parameters: {
    layout: 'fullscreen',
  },
  args: {
    run: runWithLiveHook,
    plan,
    onCancel: () => {},
    onViewLogs: () => {},
  },
  render: (args) => (
    <Box sx={{ p: 3, maxWidth: 720 }}>
      <ActiveBackupPlanRunCard {...args} />
    </Box>
  ),
} satisfies Meta<typeof ActiveBackupPlanRunCard>

export default meta

type Story = StoryObj<typeof meta>

// The changed state: a running post-backup hook streams its latest line while the
// backup itself has finished, so the activity ticker shows the live hook output.
export const LiveHookActivity: Story = {}

// The other branch: a running borg job supplies the current file for the ticker.
// No total_expected_size, so the progress row (and its "Total Source Size" label)
// is hidden.
export const BackupInProgress: Story = {
  args: {
    run: runWithBackupInProgress,
  },
}

// Total known: the progress row shows the percentage and the formatted total.
export const BackupInProgressWithKnownTotal: Story = {
  args: {
    run: runWithKnownTotal,
  },
}

// Mixed: a repository without a total stays out of the percentage.
export const BackupInProgressWithMixedTotals: Story = {
  args: {
    run: runWithMixedTotals,
  },
}

// A run that has ended: its repository and job are finished, so the card shows
// no live progress, only the run's stored message.
function finishedRun(
  id: number,
  status: 'failed' | 'cancelled',
  error_message: string
): BackupPlanRun {
  const repoRun = runWithBackupInProgress.repositories[0]
  return {
    ...runWithBackupInProgress,
    id,
    status,
    completed_at: '2026-05-23T02:14:00Z',
    error_message,
    repositories: [
      {
        ...repoRun,
        status,
        backup_job: repoRun.backup_job && {
          ...repoRun.backup_job,
          status,
          completed_at: '2026-05-23T02:14:00Z',
          progress_details: {
            original_size: 8_100_000_000,
            nfiles: 12_004,
            current_file: '',
          },
        },
      },
    ],
  }
}

// The run's stored message: each key line shows translated, a plain line (here
// a hook's own output) shows as it is, and the line breaks stay.
export const FailedWithStoredMessage: Story = {
  args: {
    run: finishedRun(
      354,
      'failed',
      [
        '{"key": "backend.errors.service.containerRestartedDuringBackup"}',
        'stop-services.sh: unit app-worker.service did not stop within 30 s',
      ].join('\n')
    ),
  },
}

// A cancelled run stores a single key and shows as a warning.
export const CancelledByUser: Story = {
  args: {
    run: finishedRun(355, 'cancelled', '{"key": "backend.errors.backup.cancelledByUser"}'),
  },
}
