import { describe, expect, it } from 'vitest'

import { agentDisplayName, agentHostnameDetail } from './agentDisplayName'

describe('agentDisplayName', () => {
  it('prefers the name chosen at enrollment over the reported hostname', () => {
    expect(agentDisplayName({ name: 'backup-01', hostname: 'node-a.example.test' })).toBe(
      'backup-01'
    )
  })

  it('falls back to the hostname, then to an empty string', () => {
    expect(agentDisplayName({ name: '', hostname: 'node-a.example.test' })).toBe(
      'node-a.example.test'
    )
    expect(agentDisplayName({ name: '', hostname: null })).toBe('')
    expect(agentDisplayName(undefined)).toBe('')
  })
})

describe('agentHostnameDetail', () => {
  it('returns the hostname only when it adds something beyond the name', () => {
    expect(agentHostnameDetail({ name: 'backup-01', hostname: 'node-a.example.test' })).toBe(
      'node-a.example.test'
    )
    expect(agentHostnameDetail({ name: 'backup-01', hostname: 'backup-01' })).toBeUndefined()
    expect(agentHostnameDetail({ name: 'backup-01', hostname: null })).toBeUndefined()
    expect(agentHostnameDetail({ name: '', hostname: 'node-a.example.test' })).toBeUndefined()
  })
})
