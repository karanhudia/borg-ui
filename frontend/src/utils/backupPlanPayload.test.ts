import { describe, expect, it } from 'vitest'

import { createInitialState, planToState } from '../pages/backup-plans/state'
import { buildBackupPlanPayload } from './backupPlanPayload'
import type { BackupPlan } from '../types'

describe('backupPlanPayload agent script hooks', () => {
  it('keeps an agent-script hook and never mirrors it to legacy columns', () => {
    const payload = buildBackupPlanPayload({
      ...createInitialState(),
      name: 'Agent plan',
      sourceDirectories: ['/data'],
      repositoryIds: [10],
      scriptHooks: [
        {
          agent_script_name: 'pre-db-dump.sh',
          is_agent_script: true,
          hook_type: 'pre-backup',
          execution_order: 1,
          enabled: true,
        },
      ],
    })

    expect(payload.script_hooks).toHaveLength(1)
    expect(payload.script_hooks?.[0]).toMatchObject({
      agent_script_name: 'pre-db-dump.sh',
      script_id: null,
      hook_type: 'pre-backup',
    })
    // Library-only legacy column stays empty for agent hooks.
    expect(payload.pre_backup_script_id ?? null).toBeNull()
  })

  it('drops hooks that reference neither a library nor an agent script', () => {
    const payload = buildBackupPlanPayload({
      ...createInitialState(),
      name: 'Empty hook plan',
      sourceDirectories: ['/data'],
      repositoryIds: [10],
      scriptHooks: [
        {
          hook_type: 'pre-backup',
          execution_order: 1,
          enabled: true,
        },
      ],
    })

    expect(payload.script_hooks).toHaveLength(0)
  })
})

describe('backupPlanPayload prune keep-within', () => {
  it('includes a trimmed keep-within interval in backup plan payloads', () => {
    const payload = buildBackupPlanPayload({
      ...createInitialState(),
      name: 'Frequent backup',
      sourceDirectories: ['/data'],
      repositoryIds: [10],
      runPruneAfter: true,
      pruneKeepWithin: ' 1d ',
    })

    expect(payload.prune_keep_within).toBe('1d')
  })

  it('normalizes a cleared keep-within interval to null in backup plan payloads', () => {
    const payload = buildBackupPlanPayload({
      ...createInitialState(),
      name: 'Frequent backup',
      sourceDirectories: ['/data'],
      repositoryIds: [10],
      runPruneAfter: true,
      pruneKeepWithin: '   ',
    })

    expect(payload.prune_keep_within).toBeNull()
  })

  it('hydrates keep-within from an existing backup plan', () => {
    const state = planToState({
      id: 1,
      name: 'Frequent backup',
      enabled: true,
      source_type: 'local',
      source_directories: ['/data'],
      source_locations: [],
      exclude_patterns: [],
      repository_run_mode: 'series',
      max_parallel_repositories: 1,
      failure_behavior: 'continue',
      schedule_enabled: false,
      timezone: 'UTC',
      archive_name_template: '{plan_name}-{repo_name}-{now}',
      compression: 'lz4',
      run_repository_scripts: true,
      run_prune_after: true,
      run_compact_after: false,
      run_check_after: false,
      run_restore_check_after: false,
      repository_count: 1,
      check_max_duration: 3600,
      prune_keep_hourly: 0,
      prune_keep_daily: 7,
      prune_keep_weekly: 4,
      prune_keep_monthly: 6,
      prune_keep_quarterly: 0,
      prune_keep_yearly: 1,
      prune_keep_within: '1d',
      repositories: [{ repository_id: 10, enabled: true, execution_order: 1 }],
    } as BackupPlan)

    expect(state.pruneKeepWithin).toBe('1d')
  })
})

describe('backupPlanPayload availability scheduling', () => {
  it('omits availability-only integers for cron schedules', () => {
    const payload = buildBackupPlanPayload({
      ...createInitialState(),
      name: 'Nightly backup',
      sourceDirectories: ['/data'],
      repositoryIds: [10],
      scheduleEnabled: false,
      scheduleMode: 'cron',
    })

    expect(payload).not.toHaveProperty('availability_check_interval_minutes')
    expect(payload).not.toHaveProperty('min_success_interval_minutes')
  })

  it('sends integer availability settings for availability schedules', () => {
    const payload = buildBackupPlanPayload({
      ...createInitialState(),
      name: 'Availability backup',
      sourceDirectories: ['/data'],
      repositoryIds: [10],
      scheduleMode: 'availability',
      availabilityCheckIntervalMinutes: 15,
      minimumSuccessIntervalHours: 4,
    })

    expect(payload).toMatchObject({
      availability_check_interval_minutes: 15,
      min_success_interval_minutes: 240,
    })
  })
})

describe('backupPlanPayload snapshot round trip', () => {
  const planWithSnapshot = (
    snapshot: NonNullable<BackupPlan['source_locations']>[number]['snapshot']
  ) =>
    ({
      id: 1,
      name: 'Snapshot plan',
      enabled: true,
      source_type: 'local',
      source_directories: ['/data'],
      source_locations: [
        {
          source_type: 'local',
          source_ssh_connection_id: null,
          agent_machine_id: null,
          paths: ['/data'],
          snapshot,
        },
      ],
      exclude_patterns: [],
      repository_run_mode: 'series',
      max_parallel_repositories: 1,
      failure_behavior: 'continue',
      schedule_enabled: false,
      timezone: 'UTC',
      archive_name_template: '{plan_name}-{repo_name}-{now}',
      compression: 'lz4',
      repository_count: 1,
      repositories: [{ repository_id: 10, enabled: true, execution_order: 1 }],
    }) as BackupPlan

  it('keeps a btrfs snapshot when an existing plan is loaded and saved', () => {
    const snapshot = { provider: 'btrfs', staging_path: '/snapshots', recursive: true } as const
    const state = planToState(planWithSnapshot(snapshot))

    expect(state.sourceLocations?.[0].snapshot).toEqual(snapshot)
    expect(buildBackupPlanPayload(state).source_locations?.[0].snapshot).toEqual(snapshot)
  })

  it('keeps a zfs snapshot when an existing plan is loaded and saved', () => {
    const snapshot = {
      provider: 'zfs',
      dataset: 'tank/data',
      mountpoint: '/data',
      recursive: false,
    } as const
    const state = planToState(planWithSnapshot(snapshot))

    expect(buildBackupPlanPayload(state).source_locations?.[0].snapshot).toEqual(snapshot)
  })
})

describe('backupPlanPayload script execution target', () => {
  const sourceHook = {
    script_id: 3,
    hook_type: 'pre-backup' as const,
    execution_order: 1,
    enabled: true,
    execution_target: 'source' as const,
  }

  it('keeps source when the plan has a single remote host', () => {
    const payload = buildBackupPlanPayload({
      ...createInitialState(),
      name: 'Remote plan',
      repositoryIds: [10],
      sourceLocations: [{ source_type: 'remote', source_ssh_connection_id: 7, paths: ['/srv'] }],
      scriptHooks: [sourceHook],
    })

    expect(payload.script_hooks?.[0].execution_target).toBe('source')
  })

  it('keeps source when the plan spans two remote hosts, for the server to refuse', () => {
    const payload = buildBackupPlanPayload({
      ...createInitialState(),
      name: 'Two hosts',
      repositoryIds: [10],
      sourceLocations: [
        { source_type: 'remote', source_ssh_connection_id: 7, paths: ['/a'] },
        { source_type: 'remote', source_ssh_connection_id: 8, paths: ['/b'] },
      ],
      scriptHooks: [sourceHook],
    })

    expect(payload.script_hooks?.[0].execution_target).toBe('source')
  })
})
