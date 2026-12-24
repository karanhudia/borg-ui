import type { ThisMachineStatus } from './useThisMachine'

const HOUR = 3_600_000
const BASE = Date.UTC(2026, 10, 28, 12, 0)

export const fixtureTimeline = Array.from({ length: 48 }, (_, i) => ({
  archive_id: 100 + i,
  name: `this-machine-2026-11-${String(26 + Math.floor(i / 24)).padStart(2, '0')}`,
  created_at: new Date(BASE - (48 - i) * HOUR).toISOString(),
  // A quiet machine with a few busy hours.
  changed_bytes: [3, 11, 27, 40].includes(i) ? 900_000_000 : 20_000_000 + (i % 5) * 9_000_000,
}))

export const protectedStatus: ThisMachineStatus = {
  enabled: true,
  configured: true,
  plan_id: 1,
  repository_id: 2,
  state: 'protected',
  last_snapshot_at: new Date(BASE - 20 * 60_000).toISOString(),
  next_snapshot_at: new Date(BASE + 40 * 60_000).toISOString(),
  space_used_bytes: 4_200_000_000,
  last_restore_check: {
    status: 'completed',
    finished_at: new Date(BASE - 2 * 24 * HOUR).toISOString(),
  },
  self_backup_supported: true,
  self_backup_included_last_run: true,
  read_all_access: true,
  skipped_paths: [],
  off_machine: true,
  in_data_volume: false,
  sources_missing: false,
  nudge_dismissed_until: null,
  kit_current: true,
  kit_prompt: false,
  last_restore: null,
  kit_downloaded_at: new Date(BASE - 3 * 24 * HOUR).toISOString(),
  new_databases: [],
  timeline: fixtureTimeline,
}

export const notSetUpStatus: ThisMachineStatus = {
  ...protectedStatus,
  configured: false,
  plan_id: null,
  repository_id: null,
  state: 'not_set_up',
  last_snapshot_at: null,
  next_snapshot_at: null,
  space_used_bytes: null,
  last_restore_check: null,
  timeline: [],
}

/** The local repository was deleted on purpose; a NAS holds the snapshots. */
export const remoteOnlyStatus: ThisMachineStatus = {
  ...protectedStatus,
  repository_id: null,
  remote_only: true,
  off_machine: true,
  space_used_bytes: null,
  last_restore_check: null,
  timeline: [],
}

/** #1764: This machine's own repository was deleted and rebuilt by hand. */
export const noRepositoryStatus: ThisMachineStatus = {
  ...protectedStatus,
  repository_id: null,
  state: 'warning',
  last_snapshot_at: null,
  space_used_bytes: null,
  last_restore_check: null,
  timeline: [],
  adoptable_repositories: [
    { id: 7, name: 'This machine (rebuilt)', path: '/data/this-machine' },
    { id: 8, name: 'External disk', path: '/mnt/usb/borg' },
  ],
}
