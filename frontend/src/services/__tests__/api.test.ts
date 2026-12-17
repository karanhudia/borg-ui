import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import MockAdapter from 'axios-mock-adapter'
import { toast } from 'react-hot-toast'
import api, {
  authAPI,
  backupPlansAPI,
  mcpAPI,
  operationsAPI,
  repositoriesAPI,
  archivesAPI as archivesApiClient,
} from '../api'
import { clearAccessToken, getAccessToken, setAccessToken } from '../authHeaders'

describe('api response interceptor', () => {
  let toastErrorSpy: ReturnType<typeof vi.spyOn>

  beforeEach(() => {
    toastErrorSpy = vi.spyOn(toast, 'error').mockReturnValue('toast-id')
  })

  afterEach(() => {
    toastErrorSpy.mockRestore()
  })

  it.each([
    ['string detail', 'backend.errors.plan.featureNotAvailable'],
    [
      'object detail',
      {
        key: 'backend.errors.plan.featureNotAvailable',
        params: { feature: 'container_backups' },
      },
    ],
    [
      'JSON string detail',
      JSON.stringify({
        key: 'backend.errors.plan.featureNotAvailable',
        params: { feature: 'container_backups' },
      }),
    ],
  ])(
    'does not show the generic permission toast for plan-gated feature errors with %s',
    async (_label, detail) => {
      const mock = new MockAdapter(api)

      try {
        mock.onPost('/backup-plans/7/run').reply(403, {
          detail,
        })

        await expect(api.post('/backup-plans/7/run')).rejects.toMatchObject({
          response: { status: 403 },
        })

        expect(toastErrorSpy).not.toHaveBeenCalledWith(
          "You don't have permission to perform this action"
        )
      } finally {
        mock.restore()
      }
    }
  )

  it('shows the generic permission toast for ordinary permission errors', async () => {
    const mock = new MockAdapter(api)

    try {
      mock.onPost('/settings/users').reply(403, { detail: 'Forbidden' })

      await expect(api.post('/settings/users')).rejects.toMatchObject({
        response: { status: 403 },
      })

      expect(toastErrorSpy).toHaveBeenCalledWith("You don't have permission to perform this action")
    } finally {
      mock.restore()
    }
  })
})

describe('a pending SSO link and the login session', () => {
  beforeEach(() => setAccessToken('login-token'))
  afterEach(() => clearAccessToken())

  const requests = [
    ['loading', () => authAPI.getPendingOidcLink()],
    ['confirming', () => authAPI.completeOidcLink('shown-link')],
  ] as const

  it.each(requests)('keeps the login when %s a link that has expired', async (_label, request) => {
    const mock = new MockAdapter(api)
    try {
      mock.onAny().reply(410, { detail: { key: 'backend.errors.auth.invalidOrExpiredToken' } })
      await expect(request()).rejects.toMatchObject({ response: { status: 410 } })
      expect(getAccessToken()).toBe('login-token')
    } finally {
      mock.restore()
    }
  })

  it.each(requests)('ends the login when %s a link without a session', async (_label, request) => {
    const mock = new MockAdapter(api)
    try {
      mock.onAny().reply(401)
      await expect(request()).rejects.toMatchObject({ response: { status: 401 } })
      expect(getAccessToken()).toBeNull()
    } finally {
      mock.restore()
    }
  })
})

describe('operationsAPI', () => {
  it('requests the queue view', async () => {
    const mock = new MockAdapter(api)
    mock.onGet('/operations/queue').reply(200, { repositories: [], limits: {}, paused: false })
    const response = await operationsAPI.getQueue()
    expect(response.data.paused).toBe(false)
    mock.restore()
  })

  it('pauses and resumes background work', async () => {
    const mock = new MockAdapter(api)
    mock.onPost('/operations/pause').reply(200, { paused: true })
    mock.onPost('/operations/resume').reply(200, { paused: false })
    await operationsAPI.pause()
    await operationsAPI.resume()
    expect(mock.history.post).toHaveLength(2)
    mock.restore()
  })

  it('updates index worker limits', async () => {
    const mock = new MockAdapter(api)
    mock.onPut('/operations/limits').reply(200, {})
    await operationsAPI.updateLimits(4)
    expect(JSON.parse(mock.history.put[0].data)).toEqual({ index_workers: 4 })
    mock.restore()
  })

  it('cancels an operation', async () => {
    const mock = new MockAdapter(api)
    mock.onPost('/operations/9/cancel').reply(200, {})
    await operationsAPI.cancel(9)
    expect(mock.history.post[0].url).toBe('/operations/9/cancel')
    mock.restore()
  })
})

describe('archivesAPI rebuild', () => {
  it('requests a rebuild from a given stage', async () => {
    const mock = new MockAdapter(api)
    mock.onPost('/repositories/3/rebuild').reply(200, { run_id: 'r1', operations: [1, 2] })
    const response = await archivesApiClient.rebuild(3, 'archives')
    expect(JSON.parse(mock.history.post[0].data)).toEqual({ from: 'archives' })
    expect(response.data.run_id).toBe('r1')
    mock.restore()
  })
})

describe('archivesAPI stored-archive methods', () => {
  it('reads the database-backed archive list', async () => {
    const mock = new MockAdapter(api)
    mock.onGet('/repositories/7/archives').reply(200, {
      archives: [],
      series: [],
      sync_state: 'fresh',
      last_synced_at: null,
      history_available: true,
    })
    await archivesApiClient.listStored(7, { series: 'nightly' })
    expect(mock.history.get[0].params).toEqual({ series: 'nightly' })
    mock.restore()
  })

  it('requests the heatmap for a repository', async () => {
    const mock = new MockAdapter(api)
    mock.onGet('/repositories/7/archives/heatmap').reply(200, {
      since: null,
      until: null,
      repository: { days: [], missed_days: [], first: null, last: null, count: 0 },
      series: [],
      cadence_known: true,
      retention_since: null,
    })
    await archivesApiClient.getHeatmap(7)
    expect(mock.history.get[0].url).toBe('/repositories/7/archives/heatmap')
    // Days are bucketed in the viewer's zone server-side (issue #1221).
    expect(mock.history.get[0].params).toEqual({
      timezone: Intl.DateTimeFormat().resolvedOptions().timeZone,
    })
    mock.restore()
  })

  it('reads a single archive', async () => {
    const mock = new MockAdapter(api)
    mock.onGet('/repositories/7/archives/12').reply(200, { id: 12 })
    const response = await archivesApiClient.getArchive(7, 12)
    expect(response.data.id).toBe(12)
    mock.restore()
  })

  it('requests changes with a compare target and change filters, serialised without indexes', async () => {
    const mock = new MockAdapter(api)
    mock.onGet('/repositories/7/archives/12/changes').reply(200, {
      archive_id: 12,
      compare_to_id: 11,
      changes: [],
      totals: { added: 0, removed: 0, modified: 0, summary: 0 },
      next_cursor: null,
      incomplete: false,
      unindexed_archive_ids: [],
    })
    await archivesApiClient.getChanges(7, 12, { compare_to: 11, change: ['added', 'removed'] })
    expect(mock.history.get[0].url).toBe('/repositories/7/archives/12/changes')
    expect(mock.history.get[0].params).toEqual({ compare_to: 11, change: ['added', 'removed'] })
    expect(mock.history.get[0].paramsSerializer).toEqual({ indexes: null })
    mock.restore()
  })

  it('reads history for one path', async () => {
    const mock = new MockAdapter(api)
    mock.onGet('/repositories/7/history').reply(200, {
      path: 'home/alex/docs/invoices.xlsx',
      entries: [],
      present: [],
      present_in_latest: false,
    })
    await archivesApiClient.getPathHistory(7, 'home/alex/docs/invoices.xlsx')
    expect(mock.history.get[0].params).toEqual({ path: 'home/alex/docs/invoices.xlsx' })
    mock.restore()
  })

  it('searches archived paths', async () => {
    const mock = new MockAdapter(api)
    mock.onGet('/repositories/7/search').reply(200, {
      query: 'invoices',
      results: [],
      truncated: false,
    })
    await archivesApiClient.search(7, 'invoices', 25)
    expect(mock.history.get[0].params).toEqual({ q: 'invoices', limit: 25 })
    mock.restore()
  })
})

describe('mcpAPI', () => {
  it('lists everyone when asked', async () => {
    const mock = new MockAdapter(api)
    mock.onGet('/settings/mcp/connections').reply(200, [])
    await mcpAPI.list(true)
    await mcpAPI.list()
    expect(mock.history.get[0].params).toEqual({ all: true })
    expect(mock.history.get[1].params).toBeUndefined()
    mock.restore()
  })

  it('pages activity by the last id', async () => {
    const mock = new MockAdapter(api)
    mock.onGet('/settings/mcp/connections/4/activity').reply(200, [])
    await mcpAPI.activity(4, 90)
    await mcpAPI.activity(4)
    expect(mock.history.get[0].params).toEqual({ limit: 50, before_id: 90 })
    expect(mock.history.get[1].params).toEqual({ limit: 50 })
    mock.restore()
  })

  it('creates, updates and revokes', async () => {
    const mock = new MockAdapter(api)
    mock.onPost('/settings/mcp/connections').reply(201, { token: 'borgui_EXAMPLE' })
    mock.onPatch('/settings/mcp/connections/3').reply(200, {})
    mock.onDelete('/settings/mcp/connections/3').reply(204)
    mock.onPut('/settings/mcp/config').reply(200, {})
    await mcpAPI.create({ name: 'laptop', access_level: 'read' })
    await mcpAPI.update(3, { name: 'renamed' })
    await mcpAPI.revoke(3)
    await mcpAPI.updateConfig({ enabled: false })
    expect(JSON.parse(mock.history.post[0].data)).toEqual({ name: 'laptop', access_level: 'read' })
    expect(JSON.parse(mock.history.patch[0].data)).toEqual({ name: 'renamed' })
    expect(mock.history.delete).toHaveLength(1)
    expect(JSON.parse(mock.history.put[0].data)).toEqual({ enabled: false })
    mock.restore()
  })
})

describe('system deletes', () => {
  it('confirms a system plan or repository only when asked', async () => {
    const mock = new MockAdapter(api)
    mock.onDelete(/.*/).reply(200, {})
    mock.onPost(/permanent-delete/).reply(200, {})
    await backupPlansAPI.delete(7, true)
    await backupPlansAPI.delete(8)
    await repositoriesAPI.deleteRepository(9, true)
    await repositoriesAPI.permanentlyDeleteRepository(
      9,
      { confirmation_phrase: 'x', understood: true },
      true
    )
    const params = [...mock.history.delete, ...mock.history.post].map((r) => r.params)
    expect(params).toEqual([
      { confirm_system: true },
      undefined,
      { confirm_system: true },
      { confirm_system: true },
    ])
    mock.restore()
  })
})
