import { useEffect, useState, type ReactNode } from 'react'
import type { Meta, StoryObj } from '@storybook/react-vite'
import MockAdapter from 'axios-mock-adapter'
import { expect, fn, userEvent, within } from 'storybook/test'
import AnalyticsConsentBanner from './AnalyticsConsentBanner'
import api from '../services/api'

// Rejects the preference save so the banner shows its retry state.
function FailingSave({ children }: { children: ReactNode }) {
  const [ready, setReady] = useState(false)
  useEffect(() => {
    const mock = new MockAdapter(api)
    mock.onPut('/settings/preferences').reply(500)
    mock.onAny().reply(200, {})
    setReady(true)
    return () => mock.restore()
  }, [])
  return ready ? <>{children}</> : null
}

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

// The save failed: the banner stays open with an error and both answers stay available.
export const SaveFailed: Story = {
  decorators: [
    (Story) => (
      <FailingSave>
        <Story />
      </FailingSave>
    ),
  ],
  play: async ({ canvasElement, args }) => {
    const canvas = within(canvasElement.ownerDocument.body)
    await userEvent.click(canvas.getByRole('button', { name: 'Allow analytics' }))
    await expect(await canvas.findByRole('alert')).toHaveTextContent(
      'Your choice could not be saved. Please try again.'
    )
    await expect(canvas.getByRole('button', { name: 'Allow analytics' })).toBeEnabled()
    await expect(args.onConsentGiven).not.toHaveBeenCalled()
  },
}
