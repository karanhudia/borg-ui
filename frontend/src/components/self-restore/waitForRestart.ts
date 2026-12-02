import { BASE_PATH } from '../../utils/basePath'

const sleep = (ms: number) => new Promise((resolve) => setTimeout(resolve, ms))

/**
 * Waits for Borg UI to come back after a restore restarted it, then sends the
 * browser to the login page. `onSlow` fires once if it takes over two minutes.
 */
export async function waitForRestart({
  onSlow,
  fetchImpl = fetch,
  interval = 1500,
  slowAfter = 120_000,
  firstDelay = 2500,
  requestTimeout = 5000,
}: {
  onSlow?: () => void
  fetchImpl?: typeof fetch
  interval?: number
  slowAfter?: number
  firstDelay?: number
  /** A request that hangs while the server comes back counts as a miss. */
  requestTimeout?: number
} = {}): Promise<void> {
  const started = Date.now()
  let warned = false
  // The process exits about a second after answering; don't catch it still up.
  await sleep(firstDelay)
  for (;;) {
    try {
      const response = await fetchImpl(`${BASE_PATH}/health`, {
        cache: 'no-store',
        signal: AbortSignal.timeout(requestTimeout),
      })
      if (response.ok) break
    } catch {
      // Down while it restarts.
    }
    if (!warned && Date.now() - started > slowAfter) {
      warned = true
      onSlow?.()
    }
    await sleep(interval)
  }
  // Under a URL prefix too (BASE_PATH is '' at the root).
  window.location.assign(`${BASE_PATH}/`)
}
