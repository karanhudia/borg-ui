import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const { toastError } = vi.hoisted(() => ({ toastError: vi.fn() }))
vi.mock('react-hot-toast', () => ({ toast: { error: toastError } }))

const fetchMock = vi.fn()

const urlTokenResponse = (token: string) =>
  Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({ token }) })

beforeEach(() => {
  fetchMock.mockReset()
  toastError.mockReset()
  vi.stubGlobal('fetch', fetchMock)
})

afterEach(() => {
  localStorage.clear()
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
  vi.resetModules()
})

describe('buildDownloadUrl', () => {
  it('omits the token parameter and asks for none when no access token exists', async () => {
    const { buildDownloadUrl } = await import('../downloadUrl')

    const url = await buildDownloadUrl('/archives/download', {
      repository: '/repo',
      archive: 'archive-1',
      file_path: '/etc/hosts',
    })

    expect(url).toContain('/api/archives/download?')
    expect(url).toContain('repository=%2Frepo')
    expect(url).toContain('archive=archive-1')
    expect(url).toContain('file_path=%2Fetc%2Fhosts')
    expect(url).not.toContain('token=')
    expect(fetchMock).not.toHaveBeenCalled()
  })

  it('puts a URL token from the server into the URL, never the access token', async () => {
    localStorage.setItem('access_token', 'jwt-token')
    fetchMock.mockReturnValue(urlTokenResponse('url-token'))
    const { buildDownloadUrl } = await import('../downloadUrl')

    const url = await buildDownloadUrl('/backup/logs/1/download')

    expect(url).toContain('/api/backup/logs/1/download?token=url-token')
    expect(url).not.toContain('jwt-token')
    expect(fetchMock).toHaveBeenCalledTimes(1)
    const [requestUrl, init] = fetchMock.mock.calls[0]
    expect(requestUrl).toMatch(/\/api\/auth\/url-token$/)
    expect(init.method).toBe('POST')
    // The access token travels in the header of that request.
    expect(init.headers['X-Borg-Authorization']).toBe('Bearer jwt-token')
    expect(JSON.parse(init.body)).toEqual({})
  })

  it('asks the local server for a URL token that carries the remote authorization', async () => {
    const {
      createRemoteBackendClient,
      setActiveBackendTarget,
      setBackendAccessToken,
      resetRemoteBackendStateForTests,
    } = await import('../../services/remoteBackends/storage')
    resetRemoteBackendStateForTests()
    localStorage.setItem('access_token', 'local-token')
    const remote = createRemoteBackendClient({
      name: 'Remote NAS',
      backendUrl: 'https://nas.example.com/borg',
    })
    setActiveBackendTarget(remote.id)
    setBackendAccessToken('remote-token', remote.id)
    fetchMock.mockReturnValue(urlTokenResponse('url-token'))
    const { buildDownloadUrl } = await import('../downloadUrl')

    const url = await buildDownloadUrl('/archives/download', { repository: 7 })

    expect(url).toContain(`/api/remote-clients/${remote.id}/proxy/api/archives/download?`)
    expect(url).toContain('repository=7')
    expect(url).toContain('token=url-token')
    expect(url).not.toContain('target_token')
    expect(url).not.toContain('local-token')
    expect(url).not.toContain('remote-token')

    const [requestUrl, init] = fetchMock.mock.calls[0]
    // The local server issues it, not the remote one behind the proxy.
    expect(requestUrl).toMatch(/\/api\/auth\/url-token$/)
    expect(requestUrl).not.toContain('remote-clients')
    expect(init.headers['X-Borg-Authorization']).toBe('Bearer local-token')
    expect(init.headers['X-Borg-Remote-Authorization']).toBe('Bearer remote-token')
    expect(JSON.parse(init.body)).toEqual({ remote_client_id: remote.id })
  })

  it('carries the remote authorization when a proxy signs the user in locally', async () => {
    const {
      createRemoteBackendClient,
      setActiveBackendTarget,
      setBackendAccessToken,
      resetRemoteBackendStateForTests,
    } = await import('../../services/remoteBackends/storage')
    resetRemoteBackendStateForTests()
    const remote = createRemoteBackendClient({
      name: 'Remote NAS',
      backendUrl: 'https://nas.example.com/borg',
    })
    setActiveBackendTarget(remote.id)
    setBackendAccessToken('remote-token', remote.id)
    fetchMock.mockReturnValue(urlTokenResponse('url-token'))
    const { buildDownloadUrl } = await import('../downloadUrl')

    const url = await buildDownloadUrl('/archives/download')

    expect(url).toContain('token=url-token')
    expect(url).not.toContain('remote-token')
    const [, init] = fetchMock.mock.calls[0]
    expect(init.headers['X-Borg-Authorization']).toBeUndefined()
    expect(init.headers['X-Borg-Remote-Authorization']).toBe('Bearer remote-token')
  })

  it('fails when the server refuses the URL token request', async () => {
    localStorage.setItem('access_token', 'jwt-token')
    fetchMock.mockReturnValue(Promise.resolve({ ok: false, status: 401 }))
    const { buildDownloadUrl } = await import('../downloadUrl')

    await expect(buildDownloadUrl('/backup/logs/1/download')).rejects.toThrow('401')
  })
})

describe('openDownloadInNewTab', () => {
  it('opens the tab at once and sends it to the download URL when the token arrives', async () => {
    localStorage.setItem('access_token', 'jwt-token')
    fetchMock.mockReturnValue(urlTokenResponse('url-token'))
    const tab = { opener: {}, location: { href: '' }, close: vi.fn() }
    const open = vi.spyOn(window, 'open').mockReturnValue(tab as unknown as Window)
    const { openDownloadInNewTab } = await import('../downloadUrl')

    const done = openDownloadInNewTab('/backup/logs/1/download')
    expect(open).toHaveBeenCalledWith('', '_blank')
    expect(tab.location.href).toBe('')
    await done

    expect(tab.opener).toBeNull()
    expect(tab.location.href).toContain('/api/backup/logs/1/download?token=url-token')
    expect(tab.close).not.toHaveBeenCalled()
  })

  it('closes the tab and tells the user when the URL token cannot be fetched', async () => {
    localStorage.setItem('access_token', 'jwt-token')
    fetchMock.mockReturnValue(Promise.resolve({ ok: false, status: 401 }))
    const tab = { opener: {}, location: { href: '' }, close: vi.fn() }
    vi.spyOn(window, 'open').mockReturnValue(tab as unknown as Window)
    const { openDownloadInNewTab } = await import('../downloadUrl')

    await openDownloadInNewTab('/backup/logs/1/download')

    expect(toastError).toHaveBeenCalledTimes(1)

    expect(tab.close).toHaveBeenCalled()
    expect(tab.location.href).toBe('')
  })
})
