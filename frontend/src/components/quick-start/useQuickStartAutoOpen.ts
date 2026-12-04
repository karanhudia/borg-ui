import { useEffect, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { useLocation } from 'react-router-dom'

import { backupPlansAPI, repositoriesAPI } from '../../services/api'

export const QUICK_START_DISMISSED_KEY = 'borg-ui.quickStart.autoOpenDismissed'

function isDismissed(): boolean {
  try {
    return localStorage.getItem(QUICK_START_DISMISSED_KEY) === '1'
  } catch {
    return true
  }
}

function markDismissed() {
  try {
    localStorage.setItem(QUICK_START_DISMISSED_KEY, '1')
  } catch {
    // Storage blocked: the sidebar button is still there.
  }
}

/**
 * Opens Quick Start once per browser on the dashboard of an empty install
 * (no repositories and no backup plans).
 *
 * `eligible`: it could open here, whatever else is on screen; `enabled`: it
 * may open now. `pending` is true while an eligible first start has not been
 * decided, so other prompts can wait for it; a failed check ends it.
 */
export function useQuickStartAutoOpen({
  enabled,
  eligible = enabled,
  onOpen,
}: {
  enabled: boolean
  eligible?: boolean
  onOpen: () => void
}): { pending: boolean } {
  const { pathname } = useLocation()
  // Also kept in state: when storage writes fail, closing must still not reopen it.
  const [dismissed, setDismissed] = useState(isDismissed)
  const possible = (eligible || enabled) && pathname === '/dashboard' && !dismissed
  const active = enabled && possible

  // Same query keys as the Repositories page and the sidebar. A cached empty
  // list may be stale (default staleTime) or kept after a failed refetch, so the
  // decision needs a fetch that succeeded after this hook mounted.
  const freshOnly = { enabled: possible, staleTime: 0, refetchOnMount: 'always' as const }
  const repositories = useQuery({
    queryKey: ['repositories'],
    queryFn: repositoriesAPI.getRepositories,
    ...freshOnly,
  })
  const plans = useQuery({
    queryKey: ['backup-plans'],
    queryFn: () => backupPlansAPI.list(),
    ...freshOnly,
  })

  const fresh = (query: typeof repositories | typeof plans) =>
    query.isFetchedAfterMount && !query.isFetching && query.isSuccess
  const settled = fresh(repositories) && fresh(plans)

  // The lists may have been fetched while opening was still blocked (another
  // dialog was up), and something may have been created since. Opening uses
  // only results fetched after it became allowed.
  const [activeSince, setActiveSince] = useState<number | null>(null)
  const { refetch: refetchRepositories } = repositories
  const { refetch: refetchPlans } = plans
  useEffect(() => {
    if (!active) {
      setActiveSince(null)
      return
    }
    setActiveSince(Date.now())
    void refetchRepositories()
    void refetchPlans()
  }, [active, refetchRepositories, refetchPlans])
  const current =
    settled &&
    activeSince !== null &&
    repositories.dataUpdatedAt >= activeSince &&
    plans.dataUpdatedAt >= activeSince
  const repositoryCount = repositories.data?.data?.repositories?.length
  const planCount = plans.data?.data?.backup_plans?.length

  useEffect(() => {
    if (!active || !current || repositoryCount !== 0 || planCount !== 0) return
    // Another tab may have opened it since this one mounted.
    if (isDismissed()) {
      setDismissed(true)
      return
    }
    markDismissed()
    setDismissed(true)
    onOpen()
  }, [active, current, repositoryCount, planCount, onOpen])

  const empty = repositoryCount === 0 && planCount === 0
  // A check that gave up (retries spent) cannot decide first start, so other
  // prompts stop waiting for it.
  const failed = [repositories, plans].some((query) => query.isError && !query.isFetching)
  return { pending: possible && !failed && (!settled || empty) }
}
