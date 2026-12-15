import type { Meta, StoryObj } from '@storybook/react-vite'
import { Box } from '@mui/material'
import { fn, screen, userEvent } from 'storybook/test'
import CurrentRunList from './CurrentRunList'
import { op } from './storyFixtures'

// A repository's current run as the Background work dialog lists it: the
// queued stats and the running check can be cancelled; the running file
// history cannot stop mid-run, so it offers nothing.
const operations = [
  op({ id: 1, kind: 'archive_sync', status: 'completed', cancellable: false }),
  op({
    id: 2,
    kind: 'check',
    category: 'maintenance',
    status: 'running',
    cancellable: true,
  }),
  op({ id: 3, kind: 'history_index', status: 'running', cancellable: false }),
  op({ id: 4, kind: 'stats', status: 'queued', cancellable: true }),
]

const meta = {
  title: 'BackgroundWork/CurrentRunList',
  component: CurrentRunList,
  args: { operations, canCancel: true, onCancel: fn(async () => ({})) },
  decorators: [
    (Story) => (
      <Box sx={{ maxWidth: 560, p: 2 }}>
        <Story />
      </Box>
    ),
  ],
} satisfies Meta<typeof CurrentRunList>

export default meta

type Story = StoryObj<typeof meta>

export const Operator: Story = {}

// Below operator on the repository: the run is listed without Cancel.
export const Viewer: Story = { args: { canCancel: false } }

export const ConfirmRunning: Story = {
  play: async () => {
    await userEvent.click(await screen.findByRole('button', { name: 'Cancel check' }))
  },
}

export const ConfirmQueued: Story = {
  play: async () => {
    await userEvent.click(await screen.findByRole('button', { name: 'Cancel Refresh stats' }))
  },
}

// Accepted: the running check reads "Cancellation requested" until its
// executor reaches its next check and the status moves on.
export const CancellationRequested: Story = {
  play: async () => {
    await userEvent.click(await screen.findByRole('button', { name: 'Cancel check' }))
    await userEvent.click(await screen.findByRole('button', { name: 'Cancel operation' }))
    await screen.findByText('Cancellation requested')
  },
}

// The run finished before the cancel reached it: the prompt closes with
// the server's 409 message.
export const AlreadyFinished: Story = {
  args: {
    onCancel: fn(async () => {
      throw {
        response: {
          status: 409,
          data: { detail: { key: 'backend.errors.operations.alreadyFinished' } },
        },
      }
    }),
  },
  play: async () => {
    await userEvent.click(await screen.findByRole('button', { name: 'Cancel check' }))
    await userEvent.click(await screen.findByRole('button', { name: 'Cancel operation' }))
    await screen.findByText('This operation already finished.')
  },
}

export const Dark: Story = { globals: { theme: 'dark' } }
