import type { StoredPruneRetention } from './archives'
/**
 * Type definitions for jobs and repositories used across the application
 *
 * Note: Job interface is intentionally flexible to accommodate various job types
 * (backup, restore, restore_check, check, compact, prune, package, rclone_sync,
 * rclone_hydrate) across different pages.
 * Most fields are optional as different contexts provide different subsets of data.
 */

import type { OperationCategory, OperationTrigger } from './operations'

export interface Job {
  id: string | number
  repository_id?: number | null
  repository?: string | null
  repository_path?: string | null
  type?: string
  status: string
  progress?: number
  progress_message?: string | null
  started_at?: string | null
  completed_at?: string | null
  error_message?: string | null
  skip_reason?: 'minimum_interval_not_elapsed' | 'source_unavailable' | 'plan_required' | null
  archive_name?: string | null
  // The stored archive's borg id; the Borg 2 client addresses archives by it.
  archive_borg_id?: string | null
  archive_pruned_at?: string | null
  package_name?: string | null
  has_logs?: boolean
  triggered_by?: string
  schedule_id?: number | null
  backup_plan_id?: number | null
  backup_plan_run_id?: number | null
  backup_plan_name?: string | null
  log_file_path?: string | null
  total_files?: number
  processed_files?: number
  total_size?: string
  processed_size?: string
  maintenance_status?: string | null
  // Sent for operation rows: whether Cancel is offered (queued, or running
  // of a kind that stops mid-run). Rows without it keep the running rule.
  cancellable?: boolean
  scheduled_job_id?: number | null
  execution_mode?: string | null
  route_strategy?: string | null
  retry_attempt?: number | null
  retry_original_job_id?: number | null
  retry_source_job_id?: number | null
  retry_requested_by_user_id?: number | null
  retry_requested_at?: string | null
  progress_details?: unknown
  kind?: string | null
  category?: OperationCategory | null
  trigger?: OperationTrigger | null
  depends_on_id?: number | null
  hook_type?: string | null
  // A prune dry run (the preview page, or the retention comparison).
  dry_run?: boolean
  prune_retention?: StoredPruneRetention | null
  progress_current?: number | null
  progress_total?: number | null
  followups?: Job[]
}

export interface Repository {
  id: number
  name: string
  path: string
  executor_type?: 'server' | 'agent'
  execution_target?: 'local' | 'ssh' | 'agent'
  mode?: 'full' | 'observe'
  encryption?: string
  compression?: string
  source_directories?: string[]
  exclude_patterns?: string[]
  custom_borg_flags?: string
  passphrase?: string
  repoSshConnectionId?: number
  sourceSshConnectionId?: number
  remote_path?: string
  created_at?: string
  updated_at?: string
}
