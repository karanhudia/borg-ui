import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { act, renderHook as renderBare } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import type { ReactNode } from 'react'

// The hook keeps module state (the shared stream and whether it was lost)
// that outlives every consumer, so each test starts from a fresh module.
let useOperationEvents: typeof import('../useOperationEvents').useOperationEvents

// One client per test, shared by every consumer rendered in it, as in the app.
let queryClient: QueryClient
const renderHook = <T,>(callback: () => T) =>
  renderBare(callback, {
    wrapper: ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
    ),
  })
const invalidations = () => vi.mocked(queryClient.invalidateQueries).mock.calls.length

class FakeEventSource {
  static instances: FakeEventSource[] = []
  onopen: (() => void) | null = null
  onmessage: ((ev: MessageEvent) => void) | null = null
  onerror: (() => void) | null = null
  closed = false
  readyState = 1
  constructor(public url: string) {
    FakeEventSource.instances.push(this)
  }
  close() {
    this.closed = true
  }
  emit(data: unknown) {
    this.onmessage?.({ data: JSON.stringify(data) } as MessageEvent)
  }
  open() {
    this.readyState = 1
    this.onopen?.()
  }
  fail() {
    this.readyState = 2
    this.onerror?.()
  }
  // a dropped stream the browser retries on its own
  drop() {
    this.readyState = 0
    this.onerror?.()
  }
}

// The stream's URL carries a URL token fetched from the server for every open.
let tokenCount = 0
const fetchUrlTokenParams = vi.fn(async (_target: { id: string }) => ({
  token: `url-token-${++tokenCount}`,
}))

vi.mock('../../services/remoteBackends/gateway', () => ({
  fetchUrlTokenParams: (target: { id: string }) => fetchUrlTokenParams(target),
  buildApiUrl: (path: string, params: Record<string, string>, target: { id: string }) =>
    `/${target.id}/api${path}?${new URLSearchParams(params)}`,
}))

// The token request resolves in a microtask; the stream opens after it.
const settle = () =>
  act(async () => {
    await Promise.resolve()
    await Promise.resolve()
  })

let activeTargetId = 'local'
let targetListener: ((reason: string) => void) | null = null

vi.mock('../../services/remoteBackends/storage', () => ({
  getActiveBackendTarget: () => ({ id: activeTargetId }),
  subscribeRemoteBackendStorage: (listener: (reason: string) => void) => {
    targetListener = listener
    return () => {
      targetListener = null
    }
  },
}))

describe('useOperationEvents', () => {
  beforeEach(async () => {
    FakeEventSource.instances = []
    tokenCount = 0
    fetchUrlTokenParams.mockClear()
    activeTargetId = 'local'
    targetListener = null
    vi.stubGlobal('EventSource', FakeEventSource)
    vi.useFakeTimers()
    queryClient = new QueryClient()
    vi.spyOn(queryClient, 'invalidateQueries')
    vi.resetModules()
    ;({ useOperationEvents } = await import('../useOperationEvents'))
  })
  afterEach(() => {
    vi.useRealTimers()
    vi.unstubAllGlobals()
  })

  it('opens a stream carrying a URL token for the active target', async () => {
    renderHook(() => useOperationEvents(vi.fn(), vi.fn()))
    expect(FakeEventSource.instances).toHaveLength(0)
    await settle()
    expect(fetchUrlTokenParams).toHaveBeenCalledWith({ id: 'local' })
    expect(FakeEventSource.instances).toHaveLength(1)
    expect(FakeEventSource.instances[0].url).toBe('/local/api/events/stream?token=url-token-1')
  })

  it('fetches a new URL token for every reopened stream', async () => {
    renderHook(() => useOperationEvents(vi.fn(), vi.fn()))
    await settle()
    FakeEventSource.instances[0].fail()
    act(() => {
      vi.advanceTimersByTime(5000)
    })
    await settle()
    expect(FakeEventSource.instances[1].url).toContain('token=url-token-2')
  })

  it('retries when the URL token cannot be fetched', async () => {
    fetchUrlTokenParams.mockRejectedValueOnce(new Error('offline'))
    renderHook(() => useOperationEvents(vi.fn(), vi.fn()))
    await settle()
    expect(FakeEventSource.instances).toHaveLength(0)

    act(() => {
      vi.advanceTimersByTime(5000)
    })
    await settle()
    expect(FakeEventSource.instances).toHaveLength(1)
    // the failed attempt counts as a lost stream
    FakeEventSource.instances[0].open()
    expect(invalidations()).toBe(1)
  })

  it('opens no stream when the last consumer left while the token was fetched', async () => {
    const { unmount } = renderHook(() => useOperationEvents(vi.fn(), vi.fn()))
    unmount()
    await settle()
    expect(FakeEventSource.instances).toHaveLength(0)
  })

  it('fetches a token again when a consumer returns while the first request hangs', async () => {
    fetchUrlTokenParams.mockReturnValueOnce(new Promise(() => {}))
    const { unmount } = renderHook(() => useOperationEvents(vi.fn(), vi.fn()))
    unmount()

    renderHook(() => useOperationEvents(vi.fn(), vi.fn()))

    await settle()
    expect(FakeEventSource.instances).toHaveLength(1)
  })

  it('opens the stream for the target that is active once the token arrives', async () => {
    renderHook(() => useOperationEvents(vi.fn(), vi.fn()))
    activeTargetId = 'remote-1'
    act(() => {
      targetListener?.('target')
    })
    await settle()
    await settle()
    expect(FakeEventSource.instances).toHaveLength(1)
    expect(FakeEventSource.instances[0].url).toContain('/remote-1/api/events/stream')
    expect(fetchUrlTokenParams).toHaveBeenLastCalledWith({ id: 'remote-1' })
  })

  it('routes operation.updated events to onUpdated', async () => {
    const onUpdated = vi.fn()
    renderHook(() => useOperationEvents(onUpdated, vi.fn()))
    await settle()
    const op = { id: 1, status: 'running' }
    FakeEventSource.instances[0].emit({ type: 'operation.updated', data: op, timestamp: 't' })
    expect(onUpdated).toHaveBeenCalledWith(op)
  })

  it('routes operation.progress events to onProgress', async () => {
    const onProgress = vi.fn()
    renderHook(() => useOperationEvents(vi.fn(), onProgress))
    await settle()
    const progress = {
      id: 1,
      progress_percent: 50,
      progress_current: 5,
      progress_total: 10,
      progress_message: null,
    }
    FakeEventSource.instances[0].emit({
      type: 'operation.progress',
      data: progress,
      timestamp: 't',
    })
    expect(onProgress).toHaveBeenCalledWith(progress)
  })

  it('ignores unrelated event types', async () => {
    const onUpdated = vi.fn()
    const onProgress = vi.fn()
    renderHook(() => useOperationEvents(onUpdated, onProgress))
    await settle()
    FakeEventSource.instances[0].emit({ type: 'connection_established', data: {}, timestamp: 't' })
    expect(onUpdated).not.toHaveBeenCalled()
    expect(onProgress).not.toHaveBeenCalled()
  })

  it('closes the stream on unmount', async () => {
    const { unmount } = renderHook(() => useOperationEvents(vi.fn(), vi.fn()))
    await settle()
    unmount()
    expect(FakeEventSource.instances[0].closed).toBe(true)
  })

  it('shares one connection across consumers and fans events out to each', async () => {
    const first = vi.fn()
    const second = vi.fn()
    const a = renderHook(() => useOperationEvents(first, vi.fn()))
    await settle()
    const b = renderHook(() => useOperationEvents(second, vi.fn()))
    await settle()

    expect(FakeEventSource.instances).toHaveLength(1)

    const op = { id: 7, status: 'running' }
    FakeEventSource.instances[0].emit({ type: 'operation.updated', data: op, timestamp: 't' })
    expect(first).toHaveBeenCalledWith(op)
    expect(second).toHaveBeenCalledWith(op)

    a.unmount()
    expect(FakeEventSource.instances[0].closed).toBe(false)
    b.unmount()
    expect(FakeEventSource.instances[0].closed).toBe(true)
  })

  it('reopens the stream after the connection dies', async () => {
    const { unmount } = renderHook(() => useOperationEvents(vi.fn(), vi.fn()))
    await settle()
    expect(FakeEventSource.instances).toHaveLength(1)

    FakeEventSource.instances[0].fail()
    expect(FakeEventSource.instances[0].closed).toBe(true)

    act(() => {
      vi.advanceTimersByTime(5000)
    })
    await settle()
    expect(FakeEventSource.instances).toHaveLength(2)
    expect(FakeEventSource.instances[1].closed).toBe(false)

    unmount()
    expect(FakeEventSource.instances[1].closed).toBe(true)
  })

  it('invalidates nothing on the first open', async () => {
    renderHook(() => useOperationEvents(vi.fn(), vi.fn()))
    await settle()
    FakeEventSource.instances[0].open()
    expect(invalidations()).toBe(0)
  })

  it('invalidates every query once the reopened stream opens', async () => {
    renderHook(() => useOperationEvents(vi.fn(), vi.fn()))
    await settle()
    renderHook(() => useOperationEvents(vi.fn(), vi.fn()))
    await settle()
    FakeEventSource.instances[0].open()

    FakeEventSource.instances[0].fail()
    act(() => {
      vi.advanceTimersByTime(5000)
    })
    await settle()
    // retrying is not being back: events are still lost until it opens
    expect(invalidations()).toBe(0)

    FakeEventSource.instances[1].open()
    // once for the stream, not once per consumer
    expect(invalidations()).toBe(1)
    expect(queryClient.invalidateQueries).toHaveBeenCalledWith()
  })

  it("invalidates after the browser's own retry of a dropped stream", async () => {
    renderHook(() => useOperationEvents(vi.fn(), vi.fn()))
    await settle()
    const stream = FakeEventSource.instances[0]
    stream.open()

    stream.drop()
    stream.drop()
    stream.open()
    // an open without a loss in between is not a reconnect
    stream.open()

    expect(FakeEventSource.instances).toHaveLength(1)
    expect(invalidations()).toBe(1)
  })

  it('invalidates nothing when a backend switch replaces a lost stream', async () => {
    renderHook(() => useOperationEvents(vi.fn(), vi.fn()))
    await settle()
    FakeEventSource.instances[0].open()
    FakeEventSource.instances[0].fail()

    activeTargetId = 'remote-1'
    act(() => {
      targetListener?.('target')
    })
    await settle()
    FakeEventSource.instances[1].open()

    expect(invalidations()).toBe(0)
  })

  it('still invalidates when the consumer that saw the loss is gone', async () => {
    // cached queries outlive the consumers, so the gap is still unrefreshed
    const { unmount } = renderHook(() => useOperationEvents(vi.fn(), vi.fn()))
    await settle()
    FakeEventSource.instances[0].open()
    FakeEventSource.instances[0].drop()
    unmount()

    renderHook(() => useOperationEvents(vi.fn(), vi.fn()))
    await settle()
    FakeEventSource.instances[1].open()

    expect(invalidations()).toBe(1)
  })

  it('invalidates nothing for a consumer that mounts after a clean idle close', async () => {
    const { unmount } = renderHook(() => useOperationEvents(vi.fn(), vi.fn()))
    await settle()
    FakeEventSource.instances[0].open()
    unmount()

    renderHook(() => useOperationEvents(vi.fn(), vi.fn()))
    await settle()
    FakeEventSource.instances[1].open()

    expect(invalidations()).toBe(0)
  })

  it('rebinds the stream when the active backend target changes', async () => {
    const { unmount } = renderHook(() => useOperationEvents(vi.fn(), vi.fn()))
    await settle()
    expect(FakeEventSource.instances).toHaveLength(1)

    activeTargetId = 'remote-1'
    act(() => {
      targetListener?.('target')
    })
    await settle()

    expect(FakeEventSource.instances[0].closed).toBe(true)
    expect(FakeEventSource.instances).toHaveLength(2)

    unmount()
    expect(FakeEventSource.instances[1].closed).toBe(true)
  })

  it('leaves the stream alone when an unrelated storage change fires', async () => {
    renderHook(() => useOperationEvents(vi.fn(), vi.fn()))
    await settle()
    act(() => {
      targetListener?.('token')
    })
    await settle()
    expect(FakeEventSource.instances).toHaveLength(1)
    expect(FakeEventSource.instances[0].closed).toBe(false)
  })
})
