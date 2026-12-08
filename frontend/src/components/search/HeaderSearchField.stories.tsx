import type { Meta, StoryObj } from '@storybook/react-vite'
import { Box } from '@mui/material'
import { HeaderSearchFieldControl } from './HeaderSearchField'

const meta = {
  title: 'Components/Search/HeaderSearchField',
  component: HeaderSearchFieldControl,
  decorators: [
    (Story) => (
      <Box
        sx={{
          display: 'flex',
          alignItems: 'center',
          p: 2,
          borderBottom: 1,
          borderColor: 'divider',
        }}
      >
        <Box sx={{ flexGrow: 1 }} />
        <Story />
      </Box>
    ),
  ],
} satisfies Meta<typeof HeaderSearchFieldControl>

export default meta
type Story = StoryObj<typeof meta>

export const Default: Story = {}
