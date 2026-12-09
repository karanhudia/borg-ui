import type { Meta, StoryObj } from '@storybook/react-vite'
import SearchIndexStateNotes from './SearchIndexStateNotes'

const meta = {
  title: 'Components/Search/SearchIndexStateNotes',
  component: SearchIndexStateNotes,
  args: {
    notIndexed: [
      { id: 4, name: 'pi-attic' },
      { id: 5, name: 'old-nas' },
    ],
    indexing: [{ id: 6, name: 'laptop' }],
    notSearched: [{ id: 7, name: 'photos' }],
  },
} satisfies Meta<typeof SearchIndexStateNotes>

export default meta
type Story = StoryObj<typeof meta>

export const AllStates: Story = {}
export const NotIndexedOnly: Story = { args: { indexing: [], notSearched: [] } }
