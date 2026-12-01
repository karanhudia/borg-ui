import type { Meta, StoryObj } from '@storybook/react-vite'
import { fn, userEvent, within } from 'storybook/test'
import { RecoveryKitDialogView } from './RecoveryKitDialog'

const kit = {
  code: 'K7QM-2XRA-9PVD-HT4W-N3CE-B6YF',
  filename: 'borg-ui-recovery-kit-homelab-2026-12-01.borgkit',
  kit_b64: '',
  fingerprint: 'f'.repeat(64),
}

const meta = {
  title: 'Components/RecoveryKitDialog',
  component: RecoveryKitDialogView,
  args: { open: true, kit, onRetry: fn(), onDownload: fn(), onClose: fn() },
} satisfies Meta<typeof RecoveryKitDialogView>

export default meta
type Story = StoryObj<typeof meta>

export const Default: Story = {}

export const Checked: Story = {
  play: async () => {
    const body = within(document.body)
    await userEvent.click(await body.findByLabelText('I saved the code somewhere off this machine'))
  },
}

export const Preparing: Story = { args: { kit: undefined, loading: true } }

export const Error: Story = {
  args: { kit: undefined, error: "Couldn't prepare the recovery kit. Try again." },
}
