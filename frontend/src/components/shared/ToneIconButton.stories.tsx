import type { Meta, StoryObj } from '@storybook/react-vite'
import { Box } from '@mui/material'
import { Download, Eye, GitCompare, RotateCcw } from 'lucide-react'
import ToneIconButton from './ToneIconButton'

const meta: Meta<typeof ToneIconButton> = {
  title: 'Shared/ToneIconButton',
  component: ToneIconButton,
  args: { onClick: () => {} },
}

export default meta
type Story = StoryObj<typeof ToneIconButton>

/** The version row's action set: View, Compare, Download, and Restore as the
 *  emphasised main action. */
export const VersionActions: Story = {
  render: (args) => (
    <Box sx={{ display: 'flex', gap: 0.5 }}>
      <ToneIconButton {...args} icon={Eye} tone="info" label="View" />
      <ToneIconButton {...args} icon={GitCompare} tone="secondary" label="Compare with previous" />
      <ToneIconButton {...args} icon={Download} tone="primary" label="Download this version" />
      <ToneIconButton
        {...args}
        icon={RotateCcw}
        tone="success"
        label="Restore this version"
        emphasis
      />
    </Box>
  ),
}

export const Disabled: Story = {
  args: {
    icon: Eye,
    tone: 'info',
    label: 'View',
    disabled: true,
    disabledReason: 'Only files up to 256 KB can be viewed',
  },
}
