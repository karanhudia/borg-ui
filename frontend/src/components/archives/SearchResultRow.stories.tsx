import type { Meta, StoryObj } from '@storybook/react-vite'
import { Box, List } from '@mui/material'
import SearchResultRow from './SearchResultRow'

const result = {
  path: 'home/alex/Documents/taxes/2025/return-final.pdf',
  first_seen_archive_id: 4,
  first_seen: '2026-05-02T02:00:00Z',
  last_seen_archive_id: 12,
  last_seen: '2026-09-13T02:00:00Z',
  archive_count: 31,
  series: 'nightly',
  present_in_latest: true,
}

const meta: Meta<typeof SearchResultRow> = {
  title: 'Components/Archives/SearchResultRow',
  component: SearchResultRow,
  args: { result, present: true, selected: false, onSelect: () => {} },
  decorators: [
    (Story) => (
      <Box sx={{ maxWidth: 380 }}>
        <List disablePadding>
          <Story />
        </List>
      </Box>
    ),
  ],
}

export default meta
type Story = StoryObj<typeof SearchResultRow>

export const Present: Story = {}
export const Selected: Story = { args: { selected: true } }
export const Removed: Story = {
  args: {
    present: false,
    result: { ...result, path: 'home/alex/Downloads/old-cv.pdf', present_in_latest: false },
  },
}
