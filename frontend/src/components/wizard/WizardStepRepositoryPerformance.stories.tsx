import { useState } from 'react'
import type { Meta, StoryObj } from '@storybook/react-vite'
import { Box } from '@mui/material'
import WizardStepRepositoryPerformance, {
  type RepositoryPerformanceStepData,
} from './WizardStepRepositoryPerformance'

const data: RepositoryPerformanceStepData = {
  compression: 'lz4',
  remotePath: '',
  customFlags: '',
  uploadRatelimitMb: '',
  indexMode: 'full',
  historyIndexExcludes: [],
}

const meta = {
  title: 'Components/Wizard/Repository Performance',
  component: WizardStepRepositoryPerformance,
  parameters: {
    layout: 'centered',
  },
  args: {
    repositoryMode: 'full',
    data,
    onChange: () => {},
  },
  render: function Render(args) {
    const [state, setState] = useState(args.data)
    return (
      <Box sx={{ width: 720, maxWidth: 'calc(100vw - 32px)' }}>
        <WizardStepRepositoryPerformance
          {...args}
          data={state}
          onChange={(patch) => setState((prev) => ({ ...prev, ...patch }))}
        />
      </Box>
    )
  },
} satisfies Meta<typeof WizardStepRepositoryPerformance>

export default meta

type Story = StoryObj<typeof meta>

/** Creating a repository: compression and upload limit up front, the rest folded away. */
export const Default: Story = {}

/** Editing a repository that already uses expert options: the section opens
 * so nothing set is hidden, and background indexing is offered. */
export const EditingWithExpertOptions: Story = {
  args: {
    repositoryId: 7,
    data: {
      ...data,
      uploadRatelimitMb: '1.5',
      remotePath: '/usr/local/bin/borg',
      customFlags: '--stats',
      indexMode: 'archives',
    },
  },
}

/** Borg 2 has no upload limit: the field is disabled and says why. */
export const Borg2WithoutUploadLimit: Story = {
  args: { borgVersion: 2, data: { ...data, uploadRatelimitMb: '1.5' } },
}

export const Borg2BehindRcloneUploadLimit: Story = {
  args: {
    borgVersion: 2,
    repositoryPath: 'rclone:b2-offsite:borg/archive',
    data: { ...data, uploadRatelimitMb: '1.5' },
  },
}

/** An observe-only repository never uploads or runs borg create. */
export const ObserveOnly: Story = {
  args: { repositoryMode: 'observe' },
}
