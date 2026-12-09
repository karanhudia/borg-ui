import type { Meta, StoryObj } from '@storybook/react-vite'
import { Box, Button, Chip, Toolbar } from '@mui/material'
import { userEvent, within } from 'storybook/test'
import { HeaderSearchFieldControl } from './HeaderSearchField'

const meta = {
  title: 'Components/Search/HeaderSearchField',
  component: HeaderSearchFieldControl,
  decorators: [
    // A crowded header like the app's: the field must stay usable beside
    // the target switcher and the account button at every width.
    (Story) => (
      <Toolbar sx={{ borderBottom: 1, borderColor: 'divider', px: { xs: 2, sm: 3 } }}>
        <Box sx={{ flexGrow: 1 }} />
        <Story />
        <Chip label="This server" sx={{ mr: 1, maxWidth: 180 }} />
        <Button variant="outlined" size="small" sx={{ whiteSpace: 'nowrap' }}>
          Alex Example
        </Button>
      </Toolbar>
    ),
  ],
} satisfies Meta<typeof HeaderSearchFieldControl>

export default meta
type Story = StoryObj<typeof meta>

export const Default: Story = {}

/** Below lg the field is an icon; opened, it covers the toolbar. */
export const CompactOpen: Story = {
  play: async ({ canvasElement }) => {
    const canvas = within(canvasElement)
    // Wide runners render the field itself; only compact ones show the icon.
    const icon = canvas.queryByRole('button', { name: 'Search all backups' })
    if (icon) await userEvent.click(icon)
    await canvas.findByRole('textbox', { name: 'Search all backups' })
  },
}
