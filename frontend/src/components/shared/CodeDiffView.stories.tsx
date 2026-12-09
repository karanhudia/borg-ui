import type { Meta, StoryObj } from '@storybook/react-vite'
import { Box } from '@mui/material'
import CodeDiffView from './CodeDiffView'

const before = `services:
  web:
    image: example/web:1.4
    ports:
      - "8080:80"
    restart: unless-stopped
`

const after = `services:
  web:
    image: example/web:1.5
    ports:
      - "8081:80"
    restart: unless-stopped
    environment:
      - LOG_LEVEL=debug
`

const meta = {
  title: 'Components/CodeDiffView',
  component: CodeDiffView,
  parameters: { layout: 'padded' },
  decorators: [
    (Story) => (
      <Box sx={{ maxWidth: 900 }}>
        <Story />
      </Box>
    ),
  ],
  args: { original: before, modified: after, path: 'example/compose.yml', height: '320px' },
} satisfies Meta<typeof CodeDiffView>

export default meta
type Story = StoryObj<typeof meta>

export const ComposeFile: Story = {}

export const Identical: Story = { args: { modified: before } }
