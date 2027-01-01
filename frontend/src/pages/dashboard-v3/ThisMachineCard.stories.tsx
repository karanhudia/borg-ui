import { Box } from '@mui/material'
import { useTheme } from '@mui/material/styles'
import type { Meta, StoryObj } from '@storybook/react-vite'
import { fn, userEvent, within } from 'storybook/test'
import { ThisMachineCard } from './ThisMachineCard'
import {
  noRepositoryStatus,
  notSetUpStatus,
  protectedStatus,
  remoteOnlyStatus,
} from './thisMachineFixtures'
import { makeT, TokenContext } from './tokens'

// Follows the Storybook theme toolbar, so each story renders both modes.
const useStoryT = () => makeT(useTheme().palette.mode === 'dark')

const meta = {
  title: 'Pages/DashboardV3/ThisMachineCard',
  component: ThisMachineCard,
  parameters: { layout: 'padded' },
  args: {
    status: protectedStatus,
    canManage: true,
    now: new Date(Date.UTC(2026, 10, 28, 12, 0)),
    browseHref: (archiveId?: number) =>
      archiveId ? `/archives/1/${archiveId}` : '/archives?repo=1',
    onAddDisk: fn(),
    onAddServer: fn(),
    onCopyToCloud: fn(),
    onDismissNudge: fn(),
    onSetUp: fn(),
    onRepoint: fn(),
  },
  render: function Render(args) {
    const T = useStoryT()
    return (
      <TokenContext.Provider value={T}>
        <Box sx={{ width: 960, maxWidth: '100%', color: T.textPrimary }}>
          <ThisMachineCard {...args} />
        </Box>
      </TokenContext.Provider>
    )
  },
} satisfies Meta<typeof ThisMachineCard>

export default meta
type Story = StoryObj<typeof meta>

export const Protected: Story = {}

export const Running: Story = {
  args: { status: { ...protectedStatus, state: 'running' } },
}

export const WarningSkippedFolders: Story = {
  args: {
    status: {
      ...protectedStatus,
      state: 'warning',
      read_all_access: false,
      skipped_paths: ['/root', '/etc/shadow', '/home/alex/.ssh'],
    },
  },
}

export const Failed: Story = {
  args: { status: { ...protectedStatus, state: 'failed' } },
}

export const NotSetUp: Story = {
  args: {
    status: notSetUpStatus,
    estimate: { bytes: 4_500_000_000, complete: true, in_data_volume: false },
  },
}

export const SameDiskNudge: Story = {
  args: { status: { ...protectedStatus, off_machine: false } },
}

export const DataVolumeNudge: Story = {
  args: { status: { ...protectedStatus, off_machine: false, in_data_volume: true } },
}

export const OffMachine: Story = {
  args: { status: { ...protectedStatus, off_machine: true } },
}

export const SelfBackupUnsupported: Story = {
  args: { status: { ...protectedStatus, self_backup_supported: false } },
}

export const MovedHost: Story = {
  args: { status: { ...protectedStatus, state: 'warning', sources_missing: true } },
}

export const RepointConfirmation: Story = {
  args: { status: { ...protectedStatus, state: 'warning', sources_missing: true } },
  play: async ({ canvasElement }) => {
    const page = within(canvasElement.ownerDocument.body)
    await userEvent.click(
      await page.findByRole('button', { name: 'Re-point This machine to this host' })
    )
    await page.findByRole('button', { name: 'Re-point and reset' })
  },
}

export const RepositoryMissing: Story = {
  args: {
    status: {
      ...protectedStatus,
      state: 'failed',
      sources_missing: true,
      repository_missing: true,
    },
  },
}

export const RemoteOnly: Story = { args: { status: remoteOnlyStatus } }

export const FirstSnapshotPending: Story = {
  args: {
    status: {
      ...protectedStatus,
      state: 'running',
      last_snapshot_at: null,
      space_used_bytes: null,
      last_restore_check: null,
      timeline: [],
    },
  },
}

export const Mobile: Story = {
  args: { status: { ...protectedStatus, off_machine: false } },
  globals: { viewport: { value: 'mobile1' } },
}

export const KitPrompt: Story = {
  args: {
    status: { ...protectedStatus, kit_current: false, kit_prompt: true },
    onSaveKit: fn(),
  },
}

export const WithSettingsRestore: Story = {
  args: { onRestoreSettings: fn() },
}

export const WarningNoReadAll: Story = {
  args: {
    status: { ...protectedStatus, state: 'warning', read_all_access: false, skipped_paths: [] },
  },
}

export const OneSnapshot: Story = {
  args: { status: { ...protectedStatus, timeline: protectedStatus.timeline.slice(-1) } },
}

export const NoRepository: Story = {
  args: { status: noRepositoryStatus, onAdopt: fn() },
}

export const NoRepositoryNothingToChoose: Story = {
  args: { status: { ...noRepositoryStatus, adoptable_repositories: [] }, onAdopt: fn() },
}
