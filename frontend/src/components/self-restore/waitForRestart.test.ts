import { describe, expect, it, vi } from 'vitest'
import { waitForRestart } from './waitForRestart'

describe('waitForRestart', () => {
  it('gives up on a hung request and keeps polling', async () => {
    const assign = vi.fn()
    vi.stubGlobal('location', { assign })
    let calls = 0
    const fetchImpl = vi.fn((_url: string, init?: RequestInit) => {
      calls += 1
      if (calls === 1) {
        // Hangs until the per-request timeout aborts it.
        return new Promise<Response>((_resolve, reject) =>
          init?.signal?.addEventListener('abort', () => reject(new Error('aborted')))
        )
      }
      return Promise.resolve({ ok: true } as Response)
    }) as unknown as typeof fetch
    await waitForRestart({ fetchImpl, interval: 5, firstDelay: 0, requestTimeout: 20 })
    expect(calls).toBe(2)
    expect(assign).toHaveBeenCalledWith('/')
    vi.unstubAllGlobals()
  })
})
