import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { thisMachineAPI } from '../../services/api'
import { EventAction, EventCategory, failureProps, trackEvent } from '../../utils/analytics'

export type ThisMachineState = 'protected' | 'running' | 'warning' | 'failed' | 'not_set_up'

export interface ThisMachineSnapshot {
  archive_id: number
  name: string
  created_at: string
  changed_bytes: number | null
}

/** A repository of the plan that can become This machine's own. */
export interface ThisMachineAdoptable {
  id: number
  name: string
  path: string
}

export interface ThisMachineStatus {
  /** False when the server turns the feature off (THIS_MACHINE_ENABLED).
   *  Older servers leave it out: only an explicit false turns it off. */
  enabled?: boolean
  configured: boolean
  plan_id: number | null
  repository_id: number | null
  state: ThisMachineState
  last_snapshot_at: string | null
  next_snapshot_at: string | null
  space_used_bytes: number | null
  last_restore_check: { status: string; finished_at: string | null } | null
  self_backup_supported: boolean
  self_backup_included_last_run: boolean
  read_all_access: boolean
  skipped_paths: string[]
  off_machine: boolean
  in_data_volume: boolean
  sources_missing: boolean
  /** The repository is gone but the plan's folders are here: perhaps a disk
   *  that isn't connected. Older servers leave it out. */
  repository_missing?: boolean
  /** No repository of its own, and the plan backs up to another machine or
   *  the cloud. Older servers leave it out. */
  remote_only?: boolean
  nudge_dismissed_until: string | null
  kit_current: boolean
  kit_prompt: boolean
  kit_downloaded_at: string | null
  last_restore: {
    status: 'applied' | 'rolled_back'
    error: string | null
    at: string | null
    /** Set when not everything could be put back; originals in rollback_dir. */
    recovery_error?: string | null
    rollback_dir?: string | null
  } | null
  new_databases: string[]
  timeline: ThisMachineSnapshot[]
  /** Set when This machine's own repository was deleted: the plan's
   *  repositories that can take its place. Older servers leave it out. */
  adoptable_repositories?: ThisMachineAdoptable[]
}

export interface ThisMachineEstimate {
  bytes: number
  complete: boolean
  in_data_volume: boolean
}

const KEY = ['this-machine']

/** The status query, shared with the first start (QuickStartProvider). */
export const thisMachineStatusQuery = {
  queryKey: KEY,
  queryFn: (): Promise<ThisMachineStatus> => thisMachineAPI.status().then((r) => r.data),
}

export function useThisMachine({ canManage }: { canManage: boolean }) {
  const queryClient = useQueryClient()
  const status = useQuery<ThisMachineStatus>({
    ...thisMachineStatusQuery,
    refetchInterval: 30_000,
  })
  const notSetUp = status.data ? status.data.enabled !== false && !status.data.configured : false
  const estimate = useQuery<ThisMachineEstimate>({
    queryKey: [...KEY, 'estimate'],
    queryFn: () => thisMachineAPI.estimate().then((r) => r.data),
    enabled: canManage && notSetUp,
    staleTime: 5 * 60_000,
  })
  const refresh = () => queryClient.invalidateQueries({ queryKey: KEY })
  const setup = useMutation({
    mutationFn: thisMachineAPI.setup,
    onSuccess: () => {
      trackEvent(EventCategory.THIS_MACHINE, EventAction.COMPLETE, {
        operation: 'setup',
        surface: 'dashboard',
      })
      return refresh()
    },
    onError: (error) =>
      trackEvent(EventCategory.THIS_MACHINE, EventAction.FAIL, {
        operation: 'setup',
        surface: 'dashboard',
        ...failureProps(error),
      }),
  })
  const dismissNudge = useMutation({
    mutationFn: thisMachineAPI.dismissNudge,
    onSuccess: refresh,
  })
  const repoint = useMutation({ mutationFn: thisMachineAPI.repoint, onSuccess: refresh })
  const adopt = useMutation({ mutationFn: thisMachineAPI.adoptRepository, onSuccess: refresh })
  return { status, estimate, setup, dismissNudge, repoint, adopt }
}
