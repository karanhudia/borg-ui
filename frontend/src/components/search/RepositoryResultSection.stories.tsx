import type { Meta, StoryObj } from '@storybook/react-vite'
import { Box } from '@mui/material'
import RepositoryResultSection from './RepositoryResultSection'
import { storyResponse } from './storyFixtures'

const meta = {
  title: 'Components/Search/RepositoryResultSection',
  component: RepositoryResultSection,
  args: {
    repository: storyResponse.repositories[0],
    query: 'invoice',
    locked: false,
    expanded: true,
    onToggle: () => {},
    selectedPath: 'home/alex/docs/invoice-2024.pdf',
    onSelect: () => {},
  },
  decorators: [
    (Story) => (
      <Box sx={{ width: 420, maxWidth: 'calc(100vw - 32px)' }}>
        <Story />
      </Box>
    ),
  ],
} satisfies Meta<typeof RepositoryResultSection>

export default meta
type Story = StoryObj<typeof meta>

export const Expanded: Story = {}
export const Collapsed: Story = { args: { expanded: false } }
export const CappedCount: Story = {
  args: {
    repository: { ...storyResponse.repositories[0], match_count: 500, match_count_capped: true },
  },
}
