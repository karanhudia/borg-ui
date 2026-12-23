import type { Meta, StoryObj } from '@storybook/react-vite'
import NotificationsLoadError from './NotificationsLoadError'

const meta = {
  title: 'Components/NotificationsLoadError',
  component: NotificationsLoadError,
  parameters: { layout: 'padded' },
  args: { onRetry: () => {} },
} satisfies Meta<typeof NotificationsLoadError>

export default meta

type Story = StoryObj<typeof meta>

export const Default: Story = {}
