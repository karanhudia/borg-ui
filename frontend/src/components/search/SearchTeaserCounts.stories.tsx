import type { Meta, StoryObj } from '@storybook/react-vite'
import SearchTeaserCounts from './SearchTeaserCounts'
import { storyResponse } from './storyFixtures'

const meta = {
  title: 'Components/Search/SearchTeaserCounts',
  component: SearchTeaserCounts,
  args: { repositories: storyResponse.repositories },
} satisfies Meta<typeof SearchTeaserCounts>

export default meta
type Story = StoryObj<typeof meta>

export const Counts: Story = {}
