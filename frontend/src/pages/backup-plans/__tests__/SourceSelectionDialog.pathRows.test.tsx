import { describe, expect, it, vi } from 'vitest'
import type { ReactNode } from 'react'

import { renderWithProviders, screen } from '../../../test/test-utils'
import { createInitialState } from '../state'
import { SourceSelectionDialog } from '../wizard-step/SourceSelectionDialog'

vi.mock('../../../components/shared/ResponsiveDialog', () => ({
  default: ({ open, children }: { open: boolean; children: ReactNode }) =>
    open ? <div role="dialog">{children}</div> : null,
}))

// #1149: each remove control names the path it removes, so it reads as part of its row.
describe('SourceSelectionDialog selected path rows', () => {
  it('ties every remove-path button to its path', async () => {
    renderWithProviders(
      <SourceSelectionDialog
        open
        wizardState={{
          ...createInitialState(),
          sourceLocations: [
            {
              source_type: 'local',
              source_ssh_connection_id: null,
              agent_machine_id: null,
              paths: ['/data/alpha', '/data/beta'],
            },
            {
              source_type: 'local',
              source_ssh_connection_id: null,
              agent_machine_id: null,
              paths: ['/data/gamma'],
            },
          ],
        }}
        sshConnections={[]}
        agentMachines={[]}
        fullRepositories={[]}
        scripts={[]}
        loadingScripts={false}
        onClose={() => {}}
        updateState={vi.fn()}
        onCreateScript={vi.fn()}
        t={((key: string) => key) as never}
      />
    )

    const buttons = await screen.findAllByRole('button', {
      name: 'backupPlans.sourceChooser.removePath',
    })
    expect(buttons).toHaveLength(3)
    expect(buttons[0]).toHaveAccessibleDescription('/data/alpha')
    expect(buttons[1]).toHaveAccessibleDescription('/data/beta')
    expect(buttons[2]).toHaveAccessibleDescription('/data/gamma')
  })
})
