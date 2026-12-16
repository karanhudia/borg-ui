import { useState } from 'react'
import type { Meta, StoryObj } from '@storybook/react-vite'
import { Box } from '@mui/material'

import ManagedAgentSelect, { type ManagedAgentSummary } from './ManagedAgentSelect'

const agents: ManagedAgentSummary[] = [
  { id: 1, name: 'backup-01', hostname: 'node-a.example.test', status: 'online' },
  { id: 2, name: 'Finance Workstation', hostname: 'finance-ws-07.example.test', status: 'offline' },
  { id: 3, name: 'media-box', hostname: 'media-box', status: 'online' },
]

const meta = {
  title: 'Components/ManagedAgentSelect',
  component: ManagedAgentSelect,
  parameters: {
    layout: 'centered',
  },
} satisfies Meta<typeof ManagedAgentSelect>

export default meta

type Story = StoryObj<typeof meta>

function ManagedAgentSelectPreview({ initialValue }: { initialValue: number | '' }) {
  const [value, setValue] = useState<number | ''>(initialValue)

  return (
    <Box sx={{ width: 420, maxWidth: 'calc(100vw - 32px)' }}>
      <ManagedAgentSelect
        value={value}
        onChange={setValue}
        agents={agents}
        label="Managed Agent"
        emptyMessage="No managed agents enrolled."
        connectedTooltip="Connected"
      />
    </Box>
  )
}

/** The enrollment name leads; the reported hostname is supporting detail. */
export const NameWithHostname: Story = {
  args: {
    value: 1,
    onChange: () => {},
    agents,
    label: 'Managed Agent',
    emptyMessage: 'No managed agents enrolled.',
  },
  render: (args) => <ManagedAgentSelectPreview initialValue={args.value} />,
}
