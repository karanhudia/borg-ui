import { useEffect, useState } from 'react'
import type { Meta, StoryObj } from '@storybook/react-vite'
import { Box } from '@mui/material'
import MockAdapter from 'axios-mock-adapter'
import api from '../services/api'
import RepositoryScriptsSection from './RepositoryScriptsSection'

const noop = () => {}

const meta = {
  title: 'Components/RepositoryScriptsSection',
  component: RepositoryScriptsSection,
  parameters: {
    layout: 'centered',
  },
  args: {
    repositoryId: null,
    preBackupScript: '',
    postBackupScript: '',
    onPreBackupScriptChange: noop,
    onPostBackupScriptChange: noop,
    onOpenPreScriptDialog: noop,
    onOpenPostScriptDialog: noop,
  },
} satisfies Meta<typeof RepositoryScriptsSection>

export default meta

type Story = StoryObj<typeof meta>

const REPOSITORY_ID = 7

const hook = {
  id: 11,
  script_id: 3,
  agent_script_name: null,
  is_agent_script: false,
  script_name: 'dump-database',
  script_description: null,
  execution_order: 1,
  enabled: true,
  custom_timeout: null,
  custom_run_on: null,
  continue_on_error: false,
  skip_on_failure: false,
  default_timeout: 300,
  default_run_on: 'always',
  parameters: [],
  parameter_values: null,
}

// a server repository: library hooks around backups, one with parameters
// that no longer match the script, one only after a successful backup
const serverHooks = {
  pre_backup: [
    hook,
    {
      ...hook,
      id: 12,
      script_id: 4,
      script_name: 'wake-nas',
      execution_order: 2,
      custom_timeout: 90,
      continue_on_error: true,
      parameters: [{ name: 'MAC', type: 'text', default: '', description: '', required: true }],
      parameter_values: {},
    },
  ],
  post_backup: [
    {
      ...hook,
      id: 13,
      script_id: 5,
      script_name: 'notify-healthchecks',
      custom_run_on: 'success',
      default_timeout: 30,
    },
  ],
  pre_restore: [],
  post_restore: [],
}

const agentHook = {
  ...hook,
  script_id: null,
  agent_script_name: 'backup-postgres',
  is_agent_script: true,
  script_name: 'backup-postgres',
  custom_timeout: 1800,
}

// a library script assigned before the repository moved to an agent
const leftoverLibraryHook = {
  ...hook,
  id: 12,
  script_id: 4,
  script_name: 'start-database',
}

// restore hooks (#1518): stop the app before files are overwritten, start it after
const stopAppHook = {
  ...agentHook,
  id: 13,
  agent_script_name: 'stop-app',
  script_name: 'stop-app',
  custom_timeout: null,
}
const startAppHook = {
  ...stopAppHook,
  id: 14,
  agent_script_name: 'start-app',
  script_name: 'start-app',
  continue_on_error: true,
}

const ScriptsPreview = ({
  repositoryId = REPOSITORY_ID,
  agentRepository = false,
  preBackupScript = '',
  postBackupScript = '',
  scripts = serverHooks,
  agentOnline = true,
}: {
  repositoryId?: number | null
  agentRepository?: boolean
  preBackupScript?: string
  postBackupScript?: string
  scripts?: Record<string, unknown[]>
  agentOnline?: boolean
}) => {
  const [pre, setPre] = useState(preBackupScript)
  const [post, setPost] = useState(postBackupScript)
  // Installed before the scripts tab mounts, restored on unmount; anything
  // the story does not answer passes through.
  const [ready, setReady] = useState(false)
  useEffect(() => {
    const mock = new MockAdapter(api, { onNoMatch: 'passthrough' })
    mock.onGet(`/repositories/${REPOSITORY_ID}/scripts`).reply(200, scripts)
    mock.onGet('/scripts').reply(200, [
      { id: 3, name: 'dump-database', description: null, timeout: 300, run_on: 'always' },
      { id: 6, name: 'stop-containers', description: null, timeout: 120, run_on: 'always' },
    ])
    mock.onGet(`/repositories/${REPOSITORY_ID}/agent-scripts`).reply(200, {
      scripts: agentOnline
        ? [
            { name: 'backup-postgres', description: 'pg_dumpall to /var/backups' },
            { name: 'stop-app', description: null },
          ]
        : [],
      agent_online: agentOnline,
    })
    setReady(true)
    return () => {
      setReady(false)
      mock.restore()
    }
  }, [scripts, agentOnline])
  if (!ready) return null
  return (
    <Box sx={{ width: 640, maxWidth: 'calc(100vw - 32px)' }}>
      <RepositoryScriptsSection
        repositoryId={repositoryId}
        preBackupScript={pre}
        postBackupScript={post}
        onPreBackupScriptChange={setPre}
        onPostBackupScriptChange={setPost}
        preHookTimeout={120}
        hookFailureMode="continue"
        onOpenPreScriptDialog={noop}
        onOpenPostScriptDialog={noop}
        agentRepository={agentRepository}
      />
    </Box>
  )
}

/** Creating a repository: only inline scripts can be written yet, and each
 * lane says when library scripts become available. */
export const NewRepository: Story = {
  render: () => <ScriptsPreview repositoryId={null} preBackupScript="wakeonlan AA:BB:CC" />,
}

/** Editing a server repository: library hooks with one caption line each,
 * and a warning chip only where something needs attention. */
export const ServerRepositoryWithScripts: Story = {
  render: () => <ScriptsPreview />,
}

const clickRestore = async ({ canvasElement }: { canvasElement: HTMLElement }) => {
  for (let i = 0; i < 100 && !canvasElement.textContent?.includes('backup-postgres'); i++) {
    await new Promise((resolve) => window.setTimeout(resolve, 20))
  }
  Array.from(canvasElement.querySelectorAll('button'))
    .find((button) => button.textContent?.startsWith('Restore'))
    ?.click()
}

/** The Restore side of the switch: library or agent scripts only, no inline. */
export const RestoreScripts: Story = {
  render: () => (
    <ScriptsPreview
      agentRepository
      scripts={{
        pre_backup: [agentHook],
        post_backup: [],
        pre_restore: [stopAppHook],
        post_restore: [startAppHook],
      }}
    />
  ),
  play: clickRestore,
}

/** A new agent repository: no inline script is offered, and agent scripts
 * are added once the repository exists. */
export const AgentRepositoryNew: Story = {
  render: () => <ScriptsPreview repositoryId={null} agentRepository />,
}

/** An agent repository with an agent hook, plus an inline script and a
 * library script from before that never run: both say so. */
export const AgentRepositoryWithHooks: Story = {
  render: () => (
    <ScriptsPreview
      agentRepository
      preBackupScript="systemctl stop postgresql"
      scripts={{
        pre_backup: [agentHook],
        post_backup: [leftoverLibraryHook],
        pre_restore: [],
        post_restore: [],
      }}
    />
  ),
}

// Opens the pre-backup hook's assign dialog the way a user does, once the
// scripts tab has loaded its hooks. The dialog renders in a portal outside
// the story canvas.
const openAssignDialog = async ({ canvasElement }: { canvasElement: HTMLElement }) => {
  for (let i = 0; i < 100 && !canvasElement.textContent?.includes('backup-postgres'); i++) {
    await new Promise((resolve) => window.setTimeout(resolve, 20))
  }
  Array.from(canvasElement.querySelectorAll('button'))
    .find((button) => button.textContent?.trim() === 'Add')
    ?.click()
}

const agentScripts = {
  pre_backup: [agentHook],
  post_backup: [],
  pre_restore: [],
  post_restore: [],
}

/** Adding a hook offers the scripts the agent publishes. */
export const AgentScriptDialog: Story = {
  render: () => <ScriptsPreview agentRepository scripts={agentScripts} />,
  play: openAssignDialog,
}

/** The agent is offline: nothing to pick, and the dialog says why. */
export const AgentScriptDialogOffline: Story = {
  render: () => <ScriptsPreview agentRepository scripts={agentScripts} agentOnline={false} />,
  play: openAssignDialog,
}
