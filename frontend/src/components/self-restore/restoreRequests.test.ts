import { afterEach, describe, expect, it } from 'vitest'
import type { InternalAxiosRequestConfig } from 'axios'
import api, { thisMachineAPI } from '../../services/api'

/** The shared client defaults to JSON, and axios turns FormData into JSON
 *  under that header; the backend reads these as multipart Form/File. */
describe('restore requests', () => {
  const original = api.defaults.adapter
  afterEach(() => {
    api.defaults.adapter = original
  })

  it.each([
    ['inspectRestore', thisMachineAPI.inspectRestore],
    ['restore', thisMachineAPI.restore],
  ])('%s sends multipart form data', async (_name, call) => {
    let sent: InternalAxiosRequestConfig | undefined
    api.defaults.adapter = async (config) => {
      sent = config
      return { data: [], status: 200, statusText: 'OK', headers: {}, config }
    }
    const form = new FormData()
    form.append('path', '/repo')
    await call(form)
    expect(sent?.data).toBeInstanceOf(FormData)
    expect(String(sent?.headers?.['Content-Type'] ?? '')).not.toContain('application/json')
  })
})
