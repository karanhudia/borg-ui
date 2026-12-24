import type { Meta, StoryObj } from '@storybook/react-vite'
import AuthLayout from './AuthLayout'

const meta: Meta<typeof AuthLayout> = {
  title: 'Components/AuthLayout',
  component: AuthLayout,
  parameters: { layout: 'fullscreen' },
}

export default meta

type Story = StoryObj<typeof AuthLayout>

export const Default: Story = {
  args: { children: null },
}
