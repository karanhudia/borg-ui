import type { Meta, StoryObj } from '@storybook/react-vite'
import { fn } from 'storybook/test'
import { WelcomeDialog } from './WelcomeDialog'

const meta = {
  title: 'Components/WelcomeDialog',
  component: WelcomeDialog,
  args: {
    open: true,
    estimate: { bytes: 4_500_000_000, complete: true, in_data_volume: false },
    onStartFresh: fn(),
    onRestore: fn(),
    onClose: fn(),
    onQuickStart: fn(),
  },
} satisfies Meta<typeof WelcomeDialog>

export default meta
type Story = StoryObj<typeof meta>

export const EstimateShown: Story = {}
export const EstimateLoading: Story = { args: { estimate: undefined, estimateLoading: true } }
export const DataVolumeWarning: Story = {
  args: { estimate: { bytes: 2_100_000_000, complete: false, in_data_volume: true } },
}
export const Starting: Story = { args: { starting: true } }
export const SetupFailed: Story = {
  args: { error: 'A plan or repository named "This machine" already exists.' },
}
export const Done: Story = { args: { done: 'started' } }
export const DoneFirstRunNotStarted: Story = { args: { done: 'notStarted' } }
export const DoneOnDataVolume: Story = {
  args: {
    done: 'started',
    estimate: { bytes: 2_100_000_000, complete: false, in_data_volume: true },
  },
}
