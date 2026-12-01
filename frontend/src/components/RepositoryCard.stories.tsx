import type { Meta, StoryObj } from '@storybook/react-vite'
import { Box } from '@mui/material'
import type { RepoAction } from '../hooks/usePermissions'
import { repositoriesAPI } from '../services/api'
import type { Repository } from '../types'
import RepositoryCard from './RepositoryCard'
import { borg1Storage, borg2Storage, unknownStorage } from './repositoryStatsFixtures'

repositoriesAPI.getRunningJobs = async (_id: number) =>
  ({
    data: {
      has_running_jobs: false,
      check_job: null,
      compact_job: null,
      prune_job: null,
      wipe_job: null,
    },

    status: 200,
    statusText: 'OK',
    headers: {},
    config: {},
  }) as Awaited<ReturnType<typeof repositoriesAPI.getRunningJobs>>

const sampleRepository: Repository = {
  id: 42,
  name: 'Production Archive',
  path: '/mnt/borg/production',
  repository_type: 'local',
  borg_version: 2,
  encryption: 'repokey-blake2',
  compression: 'zstd,6',
  source_directories: ['/srv/app', '/etc/borg-ui', '/var/lib/postgresql'],
  mode: 'full',
  archive_count: 128,
  total_size: '842.6 GB',
  last_backup: '2026-05-15T16:30:00.000Z',
  last_check: '2026-05-14T09:15:00.000Z',
  last_compact: '2026-05-10T12:00:00.000Z',
  last_prune: '2026-05-14T09:20:00.000Z',
  last_index: '2026-05-15T16:35:00.000Z',
  has_schedule: true,
  schedule_enabled: true,
  schedule_name: 'Nightly production backup',
  schedule_timezone: 'UTC',
  next_run: '2026-05-17T02:00:00.000Z',
}

/** A Borg 2 repository with its stored size (#981): the card reads the same
 * figure the archive header and the info dialog show, named by its source. */
const borg2RepositoryWithStoredSize: Repository = {
  ...sampleRepository,
  id: 44,
  name: 'Borg 2 on a store URL',
  path: 'ssh://borg@backup-host/repos/production',
  repository_type: 'sftp',
  borg_version: 2,
  archive_count: 35,
  total_size: '2.35 GB',
  storage: borg2Storage,
}

const borg1RepositoryWithStoredSize: Repository = {
  ...sampleRepository,
  id: 45,
  name: 'Borg 1 with cache statistics',
  borg_version: 1,
  archive_count: 21,
  total_size: '2.40 TB',
  storage: borg1Storage,
}

/** Just imported: the chain (stats, archive_sync, history_index) is queued,
 * so count, size and last backup read "indexing", not 0 / N/A / never (#1063). */
const freshlyImportedRepository: Repository = {
  ...sampleRepository,
  id: 46,
  name: 'Imported a moment ago',
  borg_version: 2,
  archive_count: 0,
  total_size: null,
  last_backup: null,
  last_check: null,
  last_compact: null,
  last_prune: null,
  last_index: null,
  has_schedule: false,
  schedule_enabled: false,
  schedule_name: null,
  next_run: null,
  storage: unknownStorage,
  index_pending_kinds: ['archive_sync', 'history_index', 'stats'],
}

const localRepositoryWithMirror: Repository = {
  ...sampleRepository,
  id: 43,
  name: 'Cloud Mirror Repository',
  path: '/mnt/borg/production',
  repository_type: 'local',
  storage_backend: 'local',
  rclone_storage: {
    repository_id: 43,
    backend: 'rclone',
    rclone_remote_id: 3,
    rclone_remote_name: 'local-test',
    rclone_remote_path: 'borg-ui/production',
    rclone_target: 'local-test:borg-ui/production',
    cache_path: '/mnt/borg/production',
    cache_present: true,
    sync_policy: 'after_success',
    sync_status: 'current',
    last_synced_at: '2026-05-15T16:35:00.000Z',
  },
}

const noop = () => {}
const canDo = (_action: RepoAction) => true
const defaultArgs = {
  repository: sampleRepository,
  isInJobsSet: false,
  onViewInfo: noop,
  onCheck: noop,
  onCompact: noop,
  onPrune: noop,
  onPrunePreview: noop,
  onWipeContents: noop,
  onBreakLock: noop,
  onEdit: noop,
  onDelete: noop,
  onPermanentDelete: noop,
  onBackupNow: noop,
  onViewArchives: noop,
  onViewBackupPlans: noop,
  onCreateBackupPlan: noop,
  getCompressionLabel: (compression: string) => compression.toUpperCase(),
  canManageRepository: true,
  canBreakLock: true,
  canPermanentDeleteRepository: true,
  canDo,
}

const meta = {
  title: 'Components/RepositoryCard',
  component: RepositoryCard,
  parameters: {
    layout: 'centered',
  },
} satisfies Meta<typeof RepositoryCard>

export default meta

type Story = StoryObj<typeof meta>

export const Default: Story = {
  args: defaultArgs,
  render: (args) => (
    <Box sx={{ width: 620, maxWidth: 'calc(100vw - 32px)' }}>
      <RepositoryCard {...args} />
    </Box>
  ),
}

export const PersistentArchiveSyncFailure: Story = {
  args: {
    ...defaultArgs,
    repository: {
      ...sampleRepository,
      archive_sync_warning: {
        operation_id: 72,
        last_success_at: '2026-05-15T16:35:00Z',
        error_message:
          'Saved SSH private key (ID 42) cannot be decrypted. Restore the original app SECRET_KEY (or /data/.secret_key) or re-import this SSH key.',
      },
    },
  },
  render: Default.render,
}

export const ArchiveSyncNeverSucceeded: Story = {
  args: {
    ...defaultArgs,
    repository: {
      ...sampleRepository,
      archive_sync_warning: {
        operation_id: 73,
        last_success_at: null,
        error_message: 'Connection refused. Check the repository connection and retry.',
      },
    },
  },
  render: Default.render,
}

export const ArchiveSyncRetrying: Story = {
  args: {
    ...PersistentArchiveSyncFailure.args,
    repository: {
      ...PersistentArchiveSyncFailure.args!.repository!,
      index_pending_kinds: ['archive_sync'],
    },
  },
  render: Default.render,
}

/** The next successful listing clears the standing warning. */
export const ArchiveSyncRecovered: Story = {
  args: {
    ...defaultArgs,
    repository: { ...sampleRepository, archive_sync_warning: null },
  },
  render: Default.render,
}

/** The delete is out (#1197): the delete action is disabled and shows a
 * spinner until the list no longer has the repository. */
export const SystemRepository: Story = {
  args: {
    ...defaultArgs,
    repository: { ...sampleRepository, name: 'This machine (local)', system_role: 'this_machine' },
  },
  render: Default.render,
}

export const Deleting: Story = {
  args: { ...defaultArgs, isDeleting: true },
  render: Default.render,
}

export const Borg2StoredSize: Story = {
  args: {
    ...defaultArgs,
    repository: borg2RepositoryWithStoredSize,
  },
}

export const Borg1StoredSize: Story = {
  args: {
    ...defaultArgs,
    repository: borg1RepositoryWithStoredSize,
  },
}

export const SizeUnknown: Story = {
  args: {
    ...defaultArgs,
    repository: {
      ...borg2RepositoryWithStoredSize,
      total_size: null,
      storage: { ...borg2Storage, size_bytes: null, size_source: null, measured_at: null },
    },
  },
}

export const IndexingAfterImport: Story = {
  args: {
    ...defaultArgs,
    repository: freshlyImportedRepository,
  },
}

export const SizeStillMeasuring: Story = {
  args: {
    ...defaultArgs,
    repository: {
      ...borg2RepositoryWithStoredSize,
      total_size: null,
      storage: { ...borg2Storage, size_bytes: null, size_source: null, measured_at: null },
      index_pending_kinds: ['stats'],
    },
  },
}

export const WithoutBreakLockAccess: Story = {
  args: {
    ...defaultArgs,
    canBreakLock: false,
  },
  render: (args) => (
    <Box sx={{ width: 620, maxWidth: 'calc(100vw - 32px)' }}>
      <RepositoryCard {...args} />
    </Box>
  ),
}

export const WithUploadLimit: Story = {
  args: {
    ...defaultArgs,
    repository: {
      ...sampleRepository,
      id: 52,
      name: 'Throttled Production Archive',
      upload_ratelimit_kib: 1536,
    },
  },
  render: (args) => (
    <Box sx={{ width: 620, maxWidth: 'calc(100vw - 32px)' }}>
      <RepositoryCard {...args} />
    </Box>
  ),
}

/** A Borg 2 repository with a limit stored from before: Borg 2 has no upload
 *  limit, so the card leaves it out. */
export const Borg2WithStoredUploadLimit: Story = {
  args: {
    ...defaultArgs,
    repository: {
      ...sampleRepository,
      id: 53,
      name: 'Borg 2 Archive',
      borg_version: 2,
      upload_ratelimit_kib: 1536,
    },
  },
  render: (args) => (
    <Box sx={{ width: 620, maxWidth: 'calc(100vw - 32px)' }}>
      <RepositoryCard {...args} />
    </Box>
  ),
}

export const Borg2BehindRcloneWithUploadLimit: Story = {
  args: {
    ...defaultArgs,
    repository: {
      ...sampleRepository,
      id: 54,
      name: 'Borg 2 Offsite',
      path: 'rclone:b2-offsite:borg/archive',
      borg_version: 2,
      upload_ratelimit_kib: 1536,
    },
  },
  render: (args) => (
    <Box sx={{ width: 620, maxWidth: 'calc(100vw - 32px)' }}>
      <RepositoryCard {...args} />
    </Box>
  ),
}

export const WithoutRunHistory: Story = {
  args: {
    ...defaultArgs,
    repository: {
      ...sampleRepository,
      last_check: null,
      last_compact: null,
      last_prune: null,
      last_index: null,
    },
  },
  render: (args) => (
    <Box sx={{ width: 620, maxWidth: 'calc(100vw - 32px)' }}>
      <RepositoryCard {...args} />
    </Box>
  ),
}

export const RcloneSynced: Story = {
  args: {
    ...defaultArgs,
    repository: localRepositoryWithMirror,
    onRcloneSync: noop,
    onRcloneHydrate: noop,
  },
  render: (args) => (
    <Box sx={{ width: 620, maxWidth: 'calc(100vw - 32px)' }}>
      <RepositoryCard {...args} />
    </Box>
  ),
}

export const RcloneScheduled: Story = {
  args: {
    ...defaultArgs,
    repository: {
      ...localRepositoryWithMirror,
      id: 49,
      name: 'Scheduled Cloud Mirror',
      rclone_storage: {
        ...localRepositoryWithMirror.rclone_storage!,
        repository_id: 49,
        sync_policy: 'scheduled',
        sync_status: 'current',
        sync_cron_expression: '0 */6 * * *',
        sync_timezone: 'UTC',
        next_scheduled_sync_at: '2026-05-17T06:00:00.000Z',
        latest_sync_job: {
          id: 91,
          triggered_by: 'schedule',
          status: 'completed',
          scheduled_for: '2026-05-17T00:00:00.000Z',
          completed_at: '2026-05-17T00:01:00.000Z',
          error_text: null,
          has_log: true,
        },
      },
    },
    onRcloneSync: noop,
    onRcloneHydrate: noop,
  },
  render: (args) => (
    <Box sx={{ width: 620, maxWidth: 'calc(100vw - 32px)' }}>
      <RepositoryCard {...args} />
    </Box>
  ),
}

export const EnableCloudMirror: Story = {
  args: {
    ...defaultArgs,
    repository: {
      ...sampleRepository,
      id: 46,
      name: 'Eligible Local Repository',
      storage_backend: 'local',
      execution_target: 'local',
      rclone_storage: null,
    },
  },
  render: (args) => (
    <Box sx={{ width: 620, maxWidth: 'calc(100vw - 32px)' }}>
      <RepositoryCard {...args} />
    </Box>
  ),
}

// Spec 6.8: with background work off, neither last-run entry can move, so
// the card says so instead of reading "Never".
export const BackgroundWorkOff: Story = {
  args: {
    ...defaultArgs,
    repository: {
      ...sampleRepository,
      index_mode: 'off',
      last_prune: null,
      last_index: null,
    },
  },
  render: (args) => (
    <Box sx={{ width: 620, maxWidth: 'calc(100vw - 32px)' }}>
      <RepositoryCard {...args} />
    </Box>
  ),
}

export const EnableCloudMirrorForSsh: Story = {
  args: {
    ...defaultArgs,
    repository: {
      ...sampleRepository,
      id: 47,
      name: 'SSH Repository Mirror',
      path: 'ssh://borg@storage.example:22/backups/production',
      repository_type: 'ssh',
      storage_backend: 'ssh',
      execution_target: 'ssh',
      executor_type: 'server',
      connection_id: 11,
      rclone_storage: null,
    },
  },
  render: (args) => (
    <Box sx={{ width: 620, maxWidth: 'calc(100vw - 32px)' }}>
      <RepositoryCard {...args} />
    </Box>
  ),
}

export const RemoteRepositoryWithoutPermanentDelete: Story = {
  args: {
    ...defaultArgs,
    repository: {
      ...sampleRepository,
      id: 51,
      name: 'Remote SSH Repository',
      path: 'ssh://borg@storage.example:22/backups/production',
      repository_type: 'ssh',
      storage_backend: 'ssh',
      execution_target: 'ssh',
      executor_type: 'server',
      connection_id: 11,
    },
    canPermanentDeleteRepository: false,
  },
  render: (args) => (
    <Box sx={{ width: 620, maxWidth: 'calc(100vw - 32px)' }}>
      <RepositoryCard {...args} />
    </Box>
  ),
}

export const ManagedAgentMirrorPending: Story = {
  args: {
    ...defaultArgs,
    repository: {
      ...sampleRepository,
      id: 48,
      name: 'Agent Repository Mirror',
      path: '/srv/borg/workstation',
      repository_type: 'local',
      storage_backend: 'agent_local',
      execution_target: 'agent',
      executor_type: 'agent',
      agent_machine_id: 31,
      agent_machine_name: 'workstation.local',
      agent_machine_status: 'online',
      rclone_storage: {
        repository_id: 48,
        backend: 'rclone',
        rclone_remote_id: 4,
        rclone_remote_name: 's3-archive',
        rclone_remote_path: 'borg-ui/workstation',
        rclone_target: 's3-archive:borg-ui/workstation',
        cache_path: null,
        cache_present: true,
        sync_direction: 'agent_to_remote',
        sync_policy: 'manual',
        sync_status: 'pending',
        agent_machine_name: 'workstation.local',
        agent_machine_status: 'online',
      },
    },
    onRcloneSync: noop,
    onRcloneHydrate: noop,
  },
  render: (args) => (
    <Box sx={{ width: 620, maxWidth: 'calc(100vw - 32px)' }}>
      <RepositoryCard {...args} />
    </Box>
  ),
}

export const RcloneFailed: Story = {
  args: {
    ...defaultArgs,
    repository: {
      ...localRepositoryWithMirror,
      id: 44,
      name: 'Failed Cloud Mirror',
      rclone_storage: {
        ...localRepositoryWithMirror.rclone_storage!,
        repository_id: 44,
        sync_policy: 'manual',
        sync_status: 'failed',
        last_sync_error: 'remote local-test unavailable',
      },
    },
    onRcloneSync: noop,
    onRcloneHydrate: noop,
  },
  render: (args) => (
    <Box sx={{ width: 620, maxWidth: 'calc(100vw - 32px)' }}>
      <RepositoryCard {...args} />
    </Box>
  ),
}

export const RcloneScheduledFailed: Story = {
  args: {
    ...defaultArgs,
    repository: {
      ...localRepositoryWithMirror,
      id: 50,
      name: 'Failed Scheduled Mirror',
      rclone_storage: {
        ...localRepositoryWithMirror.rclone_storage!,
        repository_id: 50,
        sync_policy: 'scheduled',
        sync_status: 'failed',
        sync_cron_expression: '*/30 * * * *',
        sync_timezone: 'UTC',
        next_scheduled_sync_at: '2026-05-17T06:30:00.000Z',
        last_sync_error: 'remote local-test unavailable',
        latest_sync_job: {
          id: 92,
          triggered_by: 'schedule',
          status: 'failed',
          scheduled_for: '2026-05-17T06:00:00.000Z',
          completed_at: '2026-05-17T06:00:04.000Z',
          error_text: 'remote local-test unavailable',
          has_log: true,
        },
      },
    },
    onRcloneSync: noop,
    onRcloneHydrate: noop,
  },
  render: (args) => (
    <Box sx={{ width: 620, maxWidth: 'calc(100vw - 32px)' }}>
      <RepositoryCard {...args} />
    </Box>
  ),
}

export const RcloneHydrationRequired: Story = {
  args: {
    ...defaultArgs,
    repository: {
      ...localRepositoryWithMirror,
      id: 45,
      name: 'Imported Cloud Mirror',
      rclone_storage: {
        ...localRepositoryWithMirror.rclone_storage!,
        repository_id: 45,
        cache_present: false,
        sync_status: 'pending',
        last_synced_at: null,
      },
    },
    onRcloneSync: noop,
    onRcloneHydrate: noop,
  },
  render: (args) => (
    <Box sx={{ width: 620, maxWidth: 'calc(100vw - 32px)' }}>
      <RepositoryCard {...args} />
    </Box>
  ),
}
