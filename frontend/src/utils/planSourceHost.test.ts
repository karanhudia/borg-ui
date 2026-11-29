import { describe, expect, it } from 'vitest'

import { planSourceHostConnectionId } from './planSourceHost'

describe('planSourceHostConnectionId', () => {
  it('returns the one host shared by every remote location, ignoring local ones', () => {
    expect(
      planSourceHostConnectionId([
        { source_type: 'local', paths: ['/a'] },
        { source_type: 'remote', source_ssh_connection_id: 7, paths: ['/b'] },
        { source_type: 'remote', source_ssh_connection_id: 7, paths: ['/c'] },
      ])
    ).toBe(7)
  })

  it('returns null when remote locations span two hosts', () => {
    expect(
      planSourceHostConnectionId([
        { source_type: 'remote', source_ssh_connection_id: 7, paths: ['/b'] },
        { source_type: 'remote', source_ssh_connection_id: 8, paths: ['/c'] },
      ])
    ).toBeNull()
  })

  it('returns null without remote locations', () => {
    expect(planSourceHostConnectionId([{ source_type: 'local', paths: ['/a'] }])).toBeNull()
    expect(planSourceHostConnectionId([])).toBeNull()
    expect(planSourceHostConnectionId(undefined)).toBeNull()
  })
})
