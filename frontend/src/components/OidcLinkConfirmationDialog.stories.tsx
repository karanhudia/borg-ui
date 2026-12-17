import type { Meta, StoryObj } from '@storybook/react-vite'
import { fn } from 'storybook/test'
import OidcLinkConfirmationDialog from './OidcLinkConfirmationDialog'

const meta = {
  title: 'Components/OidcLinkConfirmationDialog',
  component: OidcLinkConfirmationDialog,
  args: {
    identity: 'alex@identity.example',
    username: 'alex',
    isPending: false,
    onCancel: fn(),
    onConfirm: fn(),
  },
} satisfies Meta<typeof OidcLinkConfirmationDialog>

export default meta
type Story = StoryObj<typeof meta>

export const ConfirmIdentity: Story = {}
export const Submitting: Story = { args: { isPending: true } }
export const LongIdentity: Story = {
  args: { identity: 'alexandra.long-identity@identity-provider.example.com' },
}
