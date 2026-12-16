import { render, screen } from '@testing-library/react'
import { describe, expect, it } from 'vitest'

import ManagedAgentSelect from '../ManagedAgentSelect'

describe('ManagedAgentSelect', () => {
  it('shows the enrollment name as the primary label and the hostname as detail', () => {
    render(
      <ManagedAgentSelect
        value={1}
        onChange={() => {}}
        agents={[{ id: 1, name: 'backup-01', hostname: 'node-a.example.test', status: 'online' }]}
        label="Agent"
        emptyMessage="No agents"
      />
    )

    expect(screen.getByText('backup-01')).toBeInTheDocument()
    expect(screen.getByText('node-a.example.test · online')).toBeInTheDocument()
  })
})
