import type { Meta, StoryObj } from '@storybook/react-vite'
import { fn } from 'storybook/test'
import { SelfRestoreWizardView } from './SelfRestoreWizard'
import type { RestorableArchive } from './types'

const archives: RestorableArchive[] = [
  {
    repository_index: 0,
    archive: 'this-machine-2026-12-02T10:00',
    created_at: '2026-12-02T10:00:00',
    borg_ui_version: '2.6.0',
    alembic_revision: 'future',
    compatible: false,
    reason_key: 'backend.errors.thisMachine.newerBackup',
    reason_params: { version: '2.6.0' },
  },
  {
    repository_index: 0,
    archive: 'this-machine-2026-12-01T10:00',
    created_at: '2026-12-01T10:00:00',
    borg_ui_version: '2.5.0',
    alembic_revision: 'r1',
    compatible: true,
    reason_key: null,
    reason_params: {},
  },
  {
    repository_index: 0,
    archive: 'this-machine-2026-11-30T10:00',
    created_at: '2026-11-30T10:00:00',
    borg_ui_version: '2.5.0',
    alembic_revision: 'r1',
    compatible: true,
    reason_key: null,
    reason_params: {},
  },
]

const meta = {
  title: 'Components/SelfRestoreWizard',
  component: SelfRestoreWizardView,
  args: {
    open: true,
    step: 'kit',
    withKitStep: true,
    source: { kind: 'kit', file: null, code: '' },
    archives,
    selected: archives[1].archive,
    onSourceChange: fn(),
    onSelect: fn(),
    onBack: fn(),
    onNext: fn(),
    onRestore: fn(),
    onClose: fn(),
  },
} satisfies Meta<typeof SelfRestoreWizardView>

export default meta
type Story = StoryObj<typeof meta>

export const Kit: Story = {}
export const KitFilled: Story = {
  args: {
    source: {
      kind: 'kit',
      file: new File(['{}'], 'borg-ui-recovery-kit-homelab-2026-12-01.borgkit'),
      code: 'K7QM-2XRA-9PVD-HT4W-N3CE-B6YF',
    },
  },
}
export const WrongCode: Story = {
  args: {
    ...KitFilled.args,
    error: "That code doesn't open this recovery kit. Check it and try again.",
  },
}
export const ByHand: Story = {
  args: { source: { kind: 'manual', path: '/mnt/usb/borg-ui', passphrase: '' } },
}
export const Snapshots: Story = { args: { step: 'snapshot' } }
export const NoSnapshots: Story = { args: { step: 'snapshot', archives: [], selected: null } }
export const FromDashboard: Story = { args: { step: 'snapshot', withKitStep: false } }
export const Confirm: Story = { args: { step: 'confirm' } }
export const Restarting: Story = { args: { step: 'confirm', restarting: true } }
export const RestartSlow: Story = { args: { step: 'confirm', restarting: true, stuck: true } }
export const DashboardListing: Story = {
  args: { step: 'snapshot', withKitStep: false, archives: [], selected: null, busy: true },
}
export const DashboardUnreachable: Story = {
  args: {
    step: 'snapshot',
    withKitStep: false,
    archives: [],
    selected: null,
    error: "Couldn't open the repository: Repository does not exist.",
  },
}
