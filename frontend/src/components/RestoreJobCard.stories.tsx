import { Box } from '@mui/material'
import type { Meta, StoryObj } from '@storybook/react-vite'
import RestoreJobCard from './RestoreJobCard'

// Relative to load time, so the card always reads "a minute ago".
const finished = Date.now() - 60_000

const job = {
  id: 12,
  repository: '/local/var/backups/borg-ui',
  archive: 'this-machine-2026-11-20T10:00:00',
  destination: '/',
  status: 'completed_with_warnings',
  started_at: new Date(finished - 72_000).toISOString(),
  completed_at: new Date(finished).toISOString(),
}

const meta = {
  title: 'Components/RestoreJobCard',
  component: RestoreJobCard,
  parameters: { layout: 'padded' },
  render: (args) => (
    <Box sx={{ width: 640, maxWidth: '100%' }}>
      <RestoreJobCard {...args} />
    </Box>
  ),
} satisfies Meta<typeof RestoreJobCard>

export default meta
type Story = StoryObj<typeof meta>

/** This machine: root's files went next to the originals. */
export const RestoredSideBySide: Story = {
  args: {
    job: {
      ...job,
      side_by_side: [
        {
          original: '/etc/nginx',
          restored: '/etc/nginx.restored-2026-11-20',
          command:
            'sudo cp -a --no-preserve=ownership --remove-destination /etc/nginx.restored-2026-11-20/. /etc/nginx/ && sudo chown -h 33:33 /etc/nginx/sites-enabled/app.conf',
        },
        {
          original: '/root/.ssh/authorized_keys',
          restored: '/var/backups/borg-ui-restored/2026-11-20/root/.ssh/authorized_keys',
          command:
            'sudo cp -a --no-preserve=ownership --remove-destination /var/backups/borg-ui-restored/2026-11-20/root/.ssh/authorized_keys /root/.ssh/authorized_keys',
        },
      ],
    },
  },
}

export const Completed: Story = {
  args: { job: { ...job, status: 'completed' } },
}

/** The snapshot's owners could not be read: the card says to check them. */
export const OwnersUnknown: Story = {
  args: {
    job: {
      ...job,
      side_by_side: [
        {
          original: '/etc/nginx',
          restored: '/etc/nginx.restored-2026-11-20',
          command:
            'sudo cp -a --no-preserve=ownership --remove-destination /etc/nginx.restored-2026-11-20/. /etc/nginx/',
          owners_unknown: true,
        },
      ],
    },
  },
}
