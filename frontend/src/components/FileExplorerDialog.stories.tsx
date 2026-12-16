import { useEffect, useState, type ComponentProps } from 'react'
import type { Meta, StoryObj } from '@storybook/react-vite'
import { Box } from '@mui/material'
import { userEvent, within } from 'storybook/test'
import MockAdapter from 'axios-mock-adapter'

import api from '../services/api'
import FileExplorerDialog from './FileExplorerDialog'

function useMockedAgentFilesystem() {
  useEffect(() => {
    const mock = new MockAdapter(api, { onNoMatch: 'passthrough' })

    mock.onGet('/managed-machines/agents/42/filesystem/browse').reply(200, {
      current_path: '/',
      parent_path: null,
      items: [
        {
          name: 'srv',
          path: '/srv',
          type: 'directory',
          size: 0,
          modified_at: 0,
          hidden: false,
        },
        {
          name: 'backup.env',
          path: '/backup.env',
          type: 'file',
          size: 2048,
          modified_at: 1_764_500_000,
          hidden: false,
        },
      ],
    })

    return () => {
      mock.restore()
    }
  }, [])
}

function useMockedRcloneRemoteFilesystem(authorizationRequired = false) {
  useEffect(() => {
    const mock = new MockAdapter(api, { onNoMatch: 'passthrough' })

    mock.onGet('/rclone/remotes/10/browse').reply((config) => {
      if (authorizationRequired) {
        return [409, { detail: { key: 'backend.errors.rclone.authorizationRequired' } }]
      }

      const path = typeof config.params?.path === 'string' ? config.params.path : ''

      return [
        200,
        {
          path,
          entries:
            path === 'borg-ui'
              ? [
                  {
                    name: 'archives',
                    path: 'borg-ui/archives',
                    is_dir: true,
                  },
                  {
                    name: 'repository-a',
                    path: 'borg-ui/repository-a',
                    is_dir: true,
                  },
                  {
                    name: 'manifest.json',
                    path: 'borg-ui/manifest.json',
                    is_dir: false,
                  },
                ]
              : [
                  {
                    name: 'borg-ui',
                    path: 'borg-ui',
                    is_dir: true,
                  },
                ],
        },
      ]
    })

    return () => {
      mock.restore()
    }
  }, [authorizationRequired])
}

const meta = {
  title: 'Components/FileExplorerDialog',
  component: FileExplorerDialog,
  parameters: {
    layout: 'fullscreen',
  },
} satisfies Meta<typeof FileExplorerDialog>

export default meta

type Story = StoryObj<typeof meta>

function ManagedAgentBrowserStory(args: ComponentProps<typeof FileExplorerDialog>) {
  useMockedAgentFilesystem()
  const [container, setContainer] = useState<HTMLDivElement | null>(null)

  return (
    <Box ref={setContainer} sx={{ minHeight: '100vh' }}>
      {container ? <FileExplorerDialog {...args} dialogContainer={container} /> : null}
    </Box>
  )
}

function RcloneRemoteBrowserStory({
  authorizationRequired = false,
  ...args
}: ComponentProps<typeof FileExplorerDialog> & { authorizationRequired?: boolean }) {
  useMockedRcloneRemoteFilesystem(authorizationRequired)
  const [container, setContainer] = useState<HTMLDivElement | null>(null)

  return (
    <Box ref={setContainer} sx={{ minHeight: '100vh' }}>
      {container ? <FileExplorerDialog {...args} dialogContainer={container} /> : null}
    </Box>
  )
}

export const ManagedAgentBrowser: Story = {
  args: {
    open: true,
    onClose: () => {},
    onSelect: () => {},
    title: 'Select source paths',
    initialPath: '/',
    multiSelect: true,
    connectionType: 'agent',
    agentId: 42,
    agentName: 'Build Runner',
    selectMode: 'both',
  },
  render: (args) => <ManagedAgentBrowserStory {...args} />,
}

// #1149: the checkbox leads its row, right before the entry it selects.
export const ManagedAgentBrowserDirectorySelected: Story = {
  args: { ...ManagedAgentBrowser.args },
  render: (args) => <ManagedAgentBrowserStory {...args} />,
  play: async ({ canvasElement }) => {
    const checkbox = await within(canvasElement).findByRole('checkbox', { name: 'srv' })
    await userEvent.click(checkbox)
  },
}

export const RcloneRemoteBrowser: Story = {
  args: {
    open: true,
    onClose: () => {},
    onSelect: () => {},
    title: 'Browse rclone remote',
    initialPath: 'borg-ui',
    multiSelect: false,
    connectionType: 'rclone',
    rcloneRemoteId: 10,
    selectMode: 'directories',
  },
  render: (args) => <RcloneRemoteBrowserStory {...args} />,
}

export const RcloneAuthorizationRequired: Story = {
  args: { ...RcloneRemoteBrowser.args },
  render: (args) => <RcloneRemoteBrowserStory {...args} authorizationRequired />,
}
