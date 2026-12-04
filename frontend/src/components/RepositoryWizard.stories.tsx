import type { Meta, StoryObj } from '@storybook/react-vite'
import { fn } from 'storybook/test'
import RepositoryWizard from './RepositoryWizard'

// Editing the This machine repository with a passphrase it does not open
// with: the failed save stays next to the buttons, not only in a toast.
const repository = {
  id: 1,
  name: 'This machine (local)',
  path: '/local/var/backups/borg-ui',
  encryption: 'repokey-blake2',
  compression: 'lz4',
  repository_type: 'local',
  mode: 'full',
  system_role: 'this_machine',
  source_directories: [],
  exclude_patterns: [],
}

const meta = {
  title: 'Components/RepositoryWizard',
  component: RepositoryWizard,
  args: {
    open: true,
    mode: 'edit',
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    repository: repository as any,
    onClose: fn(),
    onSubmit: fn(),
  },
} satisfies Meta<typeof RepositoryWizard>

export default meta
type Story = StoryObj<typeof meta>

export const Edit: Story = {}

export const SaveFailed: Story = {
  args: {
    submitError:
      'Repository is encrypted but the passphrase is incorrect or missing. Please provide the correct passphrase.',
  },
}
