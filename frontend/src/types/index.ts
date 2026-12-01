import type { IndexMode } from './operations'

export type SourceLocationKind = 'local' | 'remote' | 'agent'
export type SourceType = SourceLocationKind | 'mixed'
export type FilesystemSnapshotProvider = 'btrfs' | 'zfs'

export interface SourceSnapshotConfig {
  provider: FilesystemSnapshotProvider
  staging_path?: string
  dataset?: string
  mountpoint?: string
  recursive?: boolean
}

export type DatabaseCaptureMode = 'dump' | 'original'

export interface SourceDatabaseSelection {
  template_id: string
  engine: string
  display_name: string
  backup_strategy: string
  detected_source_path?: string | null
  detection_label?: string | null
  capture_mode: DatabaseCaptureMode
  dump_path?: string | null
  backup_paths: string[]
  script_execution_target: 'source' | 'server'
  pre_backup_script_id?: number | null
  post_backup_script_id?: number | null
  pre_backup_script_parameters?: Record<string, string> | null
  post_backup_script_parameters?: Record<string, string> | null
  script_execution_order?: number
}

export interface SourceContainerSelection {
  container_name: string
  display_name: string
  image?: string | null
  backup_mode: 'export'
  export_path: string
  script_execution_target: 'source' | 'server'
  pre_backup_script_id?: number | null
  post_backup_script_id?: number | null
  pre_backup_script_parameters?: Record<string, string> | null
  post_backup_script_parameters?: Record<string, string> | null
  script_execution_order?: number
}

export interface SourceLocation {
  source_type: SourceLocationKind
  source_ssh_connection_id?: number | null
  agent_machine_id?: number | null
  paths: string[]
  snapshot?: SourceSnapshotConfig
  database?: SourceDatabaseSelection
  container?: SourceContainerSelection
  app?: SourceAppSelection
}

/** An app template (Immich and the like) applied to this source. */
export interface SourceAppSelection {
  template_id: string
  template_version?: number | null
  display_name: string
  /** The app's own folder; paths may also hold its external libraries. */
  root: string
  /** Plan excludes this app added, removed again with the app. */
  exclude_patterns: string[]
  script_execution_target: 'source' | 'server'
  pre_backup_script_id?: number | null
  pre_backup_script_parameters?: Record<string, string> | null
  script_execution_order?: number
}

/** Where a stored repository size came from (`repositories.total_size_source`). */
export type RepositorySizeSource =
  'borg1_cache_stats' | 'borg2_index' | 'storage_used' | 'compact_stats'

/** Where the source data size came from: the figure Borg reports for the
 * whole repository (`info` on Borg 1, a compact's statistics on Borg 2),
 * or the sum over the archive rows where there is none. */
export type RepositoryOriginalSizeSource = 'borg1_cache_stats' | 'compact_stats' | 'archives'

/** The newest successful compact's statistics (Borg 2 with `--stats`). */
export interface RepositoryCompactStats {
  repository_size?: number | null
  deduplicated_size?: number | null
  source_size?: number | null
  source_files?: number | null
  compression_factor?: number | null
  deduplication_factor?: number | null
  compaction_saved?: number | null
  object_count?: number | null
  archive_count?: number | null
  /** `rounded` when the figures were parsed from Borg's formatted output. */
  size_precision?: 'exact' | 'rounded' | string
  [key: string]: unknown
}

/**
 * The `storage` object of a repository response (#981): the stored size
 * with its provenance and time, the repository's last write, the archive
 * sums and the newest compact statistics. A `null` field is not measured
 * yet or not reported by this Borg version; `0` is a measurement. The list
 * carries the stored columns only (`archives_consistent` null), the detail
 * adds the archive figures.
 */
export interface RepositoryStorage {
  size_bytes: number | null
  size_source: RepositorySizeSource | string | null
  measured_at: string | null
  last_modified: string | null
  archives_consistent: boolean | null
  /** Whether a listing has ever completed: with `archives_consistent`
   * false, true means the sums are catching up, false that nothing has
   * produced them yet. */
  archives_listed: boolean | null
  original_size: number | null
  original_size_source: RepositoryOriginalSizeSource | string | null
  /** The time of the run that reported a repository-level source data
   * size; null when the archive index answered, which is as new as the
   * listing. */
  original_size_at: string | null
  compressed_size: number | null
  deduplicated_size: number | null
  latest_archive_files: number | null
  /** The oldest and the newest current archive; null while the archive
   * figures are withheld or unknown. */
  first_backup_at: string | null
  last_backup_at: string | null
  compact: RepositoryCompactStats | null
  compact_at: string | null
}

export interface Repository {
  passphrase_unsaved?: boolean
  id: number
  name: string
  /** Set on the repository Borg UI made to protect this machine. */
  system_role?: string | null
  path: string
  repository_type?: 'local' | 'ssh' | 'sftp' | 'rclone'
  storage_backend?: 'local' | 'ssh' | 'agent_local' | 'rclone' | 'rclone_direct'
  execution_target?: 'local' | 'ssh' | 'agent'
  executor_type?: 'server' | 'agent'
  agent_machine_id?: number | null
  agent_machine_name?: string | null
  agent_machine_status?: string | null
  has_running_maintenance?: boolean
  borg_version?: number
  host?: string
  port?: number
  username?: string
  encryption?: string
  compression?: string
  passphrase?: string
  remote_path?: string
  connection_id?: number | null
  source_directories?: string[]
  source_locations?: SourceLocation[]
  exclude_patterns?: string[]
  mode?: 'full' | 'observe'
  bypass_lock?: boolean
  custom_flags?: string | null
  upload_ratelimit_kib?: number | null
  check_extra_flags?: string | null
  archive_count?: number
  total_size?: string | null
  storage?: RepositoryStorage | null
  // Index work queued or running for the repository (#1063): `stats`,
  // `archive_sync`, `history_merge`, `history_index`.
  index_pending_kinds?: string[]
  archive_sync_warning?: {
    operation_id: number
    error_message: string
    last_success_at: string | null
  } | null
  last_backup?: string | null
  last_check?: string | null
  last_compact?: string | null
  last_prune?: string | null
  last_index?: string | null
  // How much derived data this repository refreshes (spec 6.8).
  index_mode?: IndexMode
  has_schedule?: boolean
  schedule_enabled?: boolean
  schedule_name?: string | null
  schedule_timezone?: string | null
  next_run?: string | null
  has_keyfile?: boolean
  source_ssh_connection_id?: number | null
  rclone_storage?: RcloneStorage | null
  [key: string]: unknown
}

export interface RcloneStorage {
  repository_id: number
  backend: 'rclone'
  rclone_remote_id: number
  rclone_remote_name?: string | null
  rclone_remote_path: string
  sftp_ssh_key_id?: number | null
  rclone_target?: string | null
  cache_path?: string | null
  cache_present?: boolean
  sync_direction?: 'primary_to_remote' | 'remote_to_cache' | string | null
  sync_policy: 'after_success' | 'manual' | 'scheduled'
  sync_status: 'current' | 'pending' | 'syncing' | 'failed' | 'hydrating' | string
  sync_cron_expression?: string | null
  sync_timezone?: string | null
  last_scheduled_sync_at?: string | null
  next_scheduled_sync_at?: string | null
  last_synced_at?: string | null
  last_hydrated_at?: string | null
  last_remote_check_at?: string | null
  last_sync_error?: string | null
  extra_flags?: string[]
  agent_machine_name?: string | null
  agent_machine_status?: string | null
  latest_sync_job?: {
    id: number
    triggered_by?: 'manual' | 'schedule' | 'scheduled' | string | null
    status?: string | null
    scheduled_for?: string | null
    started_at?: string | null
    completed_at?: string | null
    error_text?: string | null
    has_log?: boolean
  } | null
}

export interface Archive {
  id: string
  archive: string
  name: string
  start: string
  time: string
  triggered_by?: 'manual' | 'schedule' | 'scheduled' | string | null
  backup_job_id?: number | null
  backup_plan_id?: number | null
  backup_plan_run_id?: number | null
  scheduled_job_id?: number | null
}

export interface BackupJob {
  id: string | number
  repository: string
  repository_id?: number | null
  repository_path?: string | null
  type?: string
  status: 'running' | 'completed' | 'completed_with_warnings' | 'failed' | 'cancelled' | string
  started_at?: string
  completed_at?: string
  // null while no proportion is known (borg create reports none)
  progress?: number | null
  total_files?: number
  processed_files?: number
  total_size?: string
  processed_size?: string
  current_file?: string
  message?: string
  error_message?: string
  triggered_by?: string
  schedule_id?: number | null
  scheduled_job_id?: number | null
  has_logs?: boolean
  maintenance_status?: string
  backup_plan_id?: number | null
  backup_plan_run_id?: number | null
  backup_plan_name?: string | null
  archive_name?: string | null
  archive_pruned_at?: string | null
  execution_mode?: 'local' | 'remote_ssh' | 'agent' | string
  route_strategy?: string | null
  retry_attempt?: number | null
  retry_original_job_id?: number | null
  retry_source_job_id?: number | null
  retry_requested_by_user_id?: number | null
  retry_requested_at?: string | null
  progress_details?: {
    original_size: number
    compressed_size?: number
    deduplicated_size?: number
    nfiles: number
    current_file: string
    backup_speed?: number
    total_expected_size?: number
    estimated_time_remaining?: number
    [key: string]: unknown
  }
}

export interface RepositoryWipeArchive {
  identity: string
  name: string
  time?: string | null
  id?: string | null
  protected?: boolean
}

export type RepositoryWipeStatus =
  | 'previewed'
  | 'pending'
  | 'running'
  | 'completed'
  | 'completed_compaction_failed'
  | 'completed_with_warnings'
  | 'failed'
  | 'failed_partial'
  | 'cancelled'
  | string

export interface RepositoryWipeJob {
  id: number
  repository_id: number
  status: RepositoryWipeStatus
  phase?: string | null
  started_at?: string | null
  confirmed_at?: string | null
  completed_at?: string | null
  error_message?: string | null
  progress?: number | null
  progress_message?: string | null
  archive_count: number
  archive_fingerprint: string
  run_compact: boolean
  has_logs: boolean
  logs?: string
  archives?: RepositoryWipeArchive[]
  dry_run_output?: string
  blocked?: boolean
  blocking_reason?: string | null
  protected_archives?: string[]
}

export interface RepositoryWipePreviewRequest {
  run_compact: boolean
}

export interface RepositoryWipeExecuteRequest {
  preview_id: number
  preview_fingerprint: string
  confirmation_phrase: string
  understood: boolean
  run_compact: boolean
}

export interface BackupPlanRepositoryLink {
  id?: number
  repository_id: number
  enabled: boolean
  execution_order: number
  compression_source?: 'plan' | 'repository' | 'custom'
  compression_override?: string | null
  custom_flags_override?: string | null
  upload_ratelimit_kib_override?: number | null
  failure_behavior_override?: 'continue' | 'stop' | null
  repository?: Repository | null
}

export interface UploadRatelimitSchedulePolicy {
  label: string
  start_time: string
  end_time: string
  upload_ratelimit_kib?: number | null
}

export type BackupPlanScriptHookType = 'pre-backup' | 'post-backup'
export type BackupPlanScriptRunCondition = 'success' | 'failure' | 'warning' | 'always'
/** Where a plan script runs: the Borg UI server or the plan's single remote SSH host. */
export type BackupPlanScriptExecutionTarget = 'server' | 'source'

export interface BackupPlanScriptHook {
  id?: number | null
  // A hook references EITHER a server-side library script (script_id) OR a
  // script published by the agent (agent_script_name).
  script_id?: number | null
  agent_script_name?: string | null
  is_agent_script?: boolean
  script_name?: string
  script_description?: string | null
  hook_type: BackupPlanScriptHookType
  execution_order: number
  enabled: boolean
  custom_timeout?: number | null
  custom_run_on?: BackupPlanScriptRunCondition | null
  execution_target?: BackupPlanScriptExecutionTarget | null
  continue_on_error?: boolean | null
  skip_on_failure?: boolean | null
  default_timeout?: number | null
  default_run_on?: BackupPlanScriptRunCondition | string | null
  parameters?: Array<{
    name: string
    type: 'text' | 'password'
    default: string
    description: string
    required: boolean
  }> | null
  parameter_values?: Record<string, string> | null
}

export interface BackupPlan {
  id: number
  name: string
  /** Set on the plan Borg UI made to protect this machine. */
  system_role?: string | null
  description?: string | null
  enabled: boolean
  source_type: SourceType
  source_ssh_connection_id?: number | null
  source_directories: string[]
  source_locations?: SourceLocation[]
  exclude_patterns: string[]
  database_template_id?: string | null
  archive_name_template: string
  compression: string
  custom_flags?: string | null
  upload_ratelimit_kib?: number | null
  upload_ratelimit_schedule_policies?: UploadRatelimitSchedulePolicy[]
  repository_run_mode: 'series' | 'parallel'
  max_parallel_repositories: number
  failure_behavior: 'continue' | 'stop'
  schedule_enabled: boolean
  schedule_mode?: 'cron' | 'availability'
  cron_expression?: string | null
  timezone: string
  availability_check_interval_minutes?: number | null
  min_success_interval_minutes?: number | null
  last_run?: string | null
  next_run?: string | null
  repository_count: number
  repositories?: BackupPlanRepositoryLink[]
  pre_backup_script_id?: number | null
  post_backup_script_id?: number | null
  pre_backup_script_parameters?: Record<string, string> | null
  post_backup_script_parameters?: Record<string, string> | null
  script_hooks?: BackupPlanScriptHook[]
  run_repository_scripts?: boolean
  run_prune_after?: boolean
  prune_scope_to_plan?: boolean
  run_compact_after?: boolean
  run_check_after?: boolean
  run_restore_check_after?: boolean
  check_max_duration?: number
  check_extra_flags?: string | null
  prune_keep_hourly?: number
  prune_keep_daily?: number
  prune_keep_weekly?: number
  prune_keep_monthly?: number
  prune_keep_quarterly?: number
  prune_keep_yearly?: number
  prune_keep_within?: string | null
  created_at?: string | null
  updated_at?: string | null
}

export interface BackupPlanRunRepository {
  id: number
  repository_id?: number | null
  status: string
  started_at?: string | null
  completed_at?: string | null
  error_message?: string | null
  repository?: Repository | null
  backup_job?: BackupJob | null
}

export interface BackupPlanScriptExecution {
  id: number
  // Null for agent-published hooks (identified by script_name/agent_script_name).
  script_id: number | null
  script_name: string
  hook_type?: string | null
  status: string
  started_at?: string | null
  completed_at?: string | null
  execution_time?: number | null
  exit_code?: number | null
  error_message?: string | null
  has_logs?: boolean
  // Latest streamed line while an agent hook is running (live "current activity").
  current_line?: string | null
}

export interface BackupPlanRun {
  id: number
  backup_plan_id?: number | null
  trigger: string
  status: string
  started_at?: string | null
  completed_at?: string | null
  error_message?: string | null
  skip_reason?: 'minimum_interval_not_elapsed' | 'source_unavailable' | 'plan_required' | null
  created_at?: string | null
  retry_attempt?: number | null
  retry_original_run_id?: number | null
  retry_source_run_id?: number | null
  retry_requested_by_user_id?: number | null
  retry_requested_at?: string | null
  repositories: BackupPlanRunRepository[]
  script_executions?: BackupPlanScriptExecution[]
}

export interface BackupPlanData {
  name: string
  description?: string | null
  enabled: boolean
  source_type: SourceType
  source_ssh_connection_id?: number | null
  source_directories: string[]
  source_locations?: SourceLocation[]
  exclude_patterns?: string[]
  database_template_id?: string | null
  archive_name_template: string
  compression: string
  custom_flags?: string | null
  upload_ratelimit_kib?: number | null
  upload_ratelimit_schedule_policies?: UploadRatelimitSchedulePolicy[]
  repository_run_mode: 'series' | 'parallel'
  max_parallel_repositories: number
  failure_behavior: 'continue' | 'stop'
  schedule_enabled: boolean
  schedule_mode?: 'cron' | 'availability'
  cron_expression?: string | null
  timezone: string
  availability_check_interval_minutes?: number
  min_success_interval_minutes?: number
  pre_backup_script_id?: number | null
  post_backup_script_id?: number | null
  pre_backup_script_parameters?: Record<string, string> | null
  post_backup_script_parameters?: Record<string, string> | null
  script_hooks?: BackupPlanScriptHook[]
  run_repository_scripts: boolean
  run_prune_after: boolean
  prune_scope_to_plan?: boolean
  run_compact_after: boolean
  run_check_after: boolean
  run_restore_check_after: boolean
  check_max_duration: number
  check_extra_flags?: string | null
  prune_keep_hourly: number
  prune_keep_daily: number
  prune_keep_weekly: number
  prune_keep_monthly: number
  prune_keep_quarterly: number
  prune_keep_yearly: number
  prune_keep_within?: string | null
  repositories: BackupPlanRepositoryLink[]
  clear_legacy_source_repository_ids?: number[]
}
