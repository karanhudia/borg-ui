import type { Meta, StoryObj } from '@storybook/react-vite'
import { expect, fn, within } from 'storybook/test'
import AnalyticsConsentBanner from './AnalyticsConsentBanner'

// The post-login analytics banner. Nothing is pre-set: the user answers with one
// of two equal-size buttons, and no answer is recorded until one is pressed.
const meta = {
  title: 'Components/AnalyticsConsentBanner',
  component: AnalyticsConsentBanner,
  args: {
    onConsentGiven: fn(),
  },
} satisfies Meta<typeof AnalyticsConsentBanner>

export default meta

type Story = StoryObj<typeof meta>

export const Default: Story = {
  play: async ({ canvasElement, args }) => {
    const canvas = within(canvasElement.ownerDocument.body)
    await expect(canvas.getByRole('button', { name: 'Allow analytics' })).toBeEnabled()
    await expect(canvas.getByRole('button', { name: 'No thanks' })).toBeEnabled()
    await expect(canvas.queryByRole('switch')).toBeNull()
    await expect(args.onConsentGiven).not.toHaveBeenCalled()
  },
}
