import { useEffect, useState, type ReactNode } from 'react'
import type { Meta, StoryObj } from '@storybook/react-vite'
import MockAdapter from 'axios-mock-adapter'
import { userEvent, within } from 'storybook/test'
import { Box } from '@mui/material'
import api from '../../services/api'
import RepositoryResultSection from './RepositoryResultSection'
import { storyResponse } from './storyFixtures'

function FailingShowAll({ children }: { children: ReactNode }) {
  // Installed during the first render so the click below meets it.
  const [mock] = useState(() => {
    const mock = new MockAdapter(api, { onNoMatch: 'passthrough' })
    mock.onGet(/search/).reply(500)
    return mock
  })
  useEffect(() => () => mock.restore(), [mock])
  return <>{children}</>
}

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
export const ShowAllFailed: Story = {
  decorators: [
    (Story) => (
      <FailingShowAll>
        <Story />
      </FailingShowAll>
    ),
  ],
  play: async ({ canvasElement }) => {
    const canvas = within(canvasElement)
    await userEvent.click(await canvas.findByRole('button', { name: /Show all/ }))
    await canvas.findByRole('button', { name: 'Try again' }, { timeout: 5000 })
  },
}
