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

  it('follows a database source that runs its scripts on its own host', () => {
    expect(
      planSourceHostConnectionId([
        { source_type: 'remote', source_ssh_connection_id: 7, paths: ['/b'] },
        {
          source_type: 'remote',
          source_ssh_connection_id: 8,
          paths: ['/c'],
          database: {
            template_id: 'sqlite',
            engine: 'SQLite',
            display_name: 'App DB',
            backup_strategy: 'online_backup',
            capture_mode: 'dump',
            backup_paths: ['/c'],
            script_execution_target: 'source',
          },
        },
      ])
    ).toBe(8)
  })

  it('returns null without remote locations', () => {
    expect(planSourceHostConnectionId([{ source_type: 'local', paths: ['/a'] }])).toBeNull()
    expect(planSourceHostConnectionId([])).toBeNull()
    expect(planSourceHostConnectionId(undefined)).toBeNull()
  })
})
