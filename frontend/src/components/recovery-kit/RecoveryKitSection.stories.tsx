import type { Meta, StoryObj } from '@storybook/react-vite'
import { RecoveryKitSection } from './RecoveryKitSection'

const now = new Date(Date.UTC(2026, 11, 1, 12, 0))

const meta = {
  title: 'Components/RecoveryKitSection',
  component: RecoveryKitSection,
  parameters: { layout: 'padded' },
  args: {
    now,
    current: true,
    downloadedAt: new Date(now.getTime() - 3 * 86_400_000).toISOString(),
  },
} satisfies Meta<typeof RecoveryKitSection>

export default meta
type Story = StoryObj<typeof meta>

export const UpToDate: Story = {}
export const Stale: Story = { args: { current: false } }
export const NeverSaved: Story = { args: { downloadedAt: null, current: false } }
