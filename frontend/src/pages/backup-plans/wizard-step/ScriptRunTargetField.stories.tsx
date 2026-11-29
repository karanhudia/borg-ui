import type { Meta, StoryObj } from '@storybook/react-vite'
import { Box } from '@mui/material'
import { useState } from 'react'

import type { BackupPlanScriptExecutionTarget } from '../../../types'
import { ScriptRunTargetField } from './ScriptRunTargetField'

const translations: Record<string, string> = {
  'backupPlans.wizard.scripts.runOn': 'Run on',
  'backupPlans.wizard.scripts.runOnServer': 'Borg UI server',
  'backupPlans.wizard.scripts.runOnHelp':
    "Choose the source host to run this script over the plan's SSH connection.",
}

const t = (key: string) => translations[key] || key

function Field({
  initial,
  hostLabel = 'app-server (backup@app-server.example:22)',
  error,
}: {
  initial: BackupPlanScriptExecutionTarget
  hostLabel?: string
  error?: string
}) {
  const [value, setValue] = useState(initial)
  return (
    <Box sx={{ width: 520, maxWidth: 'calc(100vw - 32px)' }}>
      <ScriptRunTargetField
        value={value}
        hostLabel={hostLabel}
        error={error}
        onChange={setValue}
        t={t as never}
      />
    </Box>
  )
}

const meta: Meta = {
  title: 'Backup Plans/ScriptRunTargetField',
  parameters: { layout: 'centered' },
}

export default meta

type Story = StoryObj

export const OnServer: Story = { render: () => <Field initial="server" /> }

export const OnSourceHost: Story = { render: () => <Field initial="source" /> }

export const NoSingleSourceHost: Story = {
  render: () => (
    <Field
      initial="source"
      hostLabel="No single source host"
      error="This plan's remote sources are on more than one SSH host. Choose Borg UI server to save."
    />
  ),
}
