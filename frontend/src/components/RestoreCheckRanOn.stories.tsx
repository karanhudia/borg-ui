import type { Meta, StoryObj } from '@storybook/react-vite'
import { Box, Stack } from '@mui/material'
import RestoreCheckRanOn from './RestoreCheckRanOn'

const meta = {
  title: 'Components/RestoreCheckRanOn',
  component: RestoreCheckRanOn,
} satisfies Meta<typeof RestoreCheckRanOn>

export default meta

type Story = StoryObj<typeof meta>

const all = () => (
  <Box sx={{ p: 3, width: 180 }}>
    <Stack spacing={1.5}>
      <RestoreCheckRanOn ranOn="host" />
      <RestoreCheckRanOn ranOn="agent" agent="accounting-nas" />
      <RestoreCheckRanOn ranOn="agent" agent="a-very-long-agent-name-in-the-office" />
      <RestoreCheckRanOn ranOn="agent" />
      <RestoreCheckRanOn ranOn="unknown" />
    </Stack>
  </Box>
)

export const AllPlaces: Story = { render: all }

export const AllPlacesDark: Story = { globals: { theme: 'dark' }, render: all }
