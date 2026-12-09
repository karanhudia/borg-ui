import { useState, type ReactNode } from 'react'
import type { Meta, StoryObj } from '@storybook/react-vite'
import { useQueryClient } from '@tanstack/react-query'
import FilePeekDialog from './FilePeekDialog'
import type { HistoryEntry } from '../../types/archives'

const repository = { id: 7, borg_version: 1 }
const path = 'example/app/compose.yml'

const entry = (overrides: Partial<HistoryEntry>): HistoryEntry => ({
  archive_id: 2,
  archive_name: 'nightly-2026-09-02',
  borg_id: '0000000000000000000000000000000000000000000000000000000000c0ffee',
  series: 'nightly',
  start: '2026-09-02T02:00:00Z',
  change: 'modified',
  size_before: 118,
  size_after: 156,
  mode_changed: false,
  owner_changed: false,
  ...overrides,
})

const newer = entry({})
const older = entry({
  archive_id: 1,
  archive_name: 'nightly-2026-09-01',
  borg_id: '0000000000000000000000000000000000000000000000000000000000decade',
  start: '2026-09-01T02:00:00Z',
  change: 'added',
  size_before: null,
  size_after: 118,
})

const olderText = `services:
  web:
    image: example/web:1.4
    ports:
      - "8080:80"
    restart: unless-stopped
`
const newerText = `services:
  web:
    image: example/web:1.5
    ports:
      - "8081:80"
    restart: unless-stopped
    environment:
      - LOG_LEVEL=debug
`

// The dialog reads each version through react-query: seed the preview's
// client, since Storybook has no backend. A story without seed data shows
// the failed state (the real fetch has nowhere to go).
function Seeded({
  texts,
  children,
}: {
  texts: [HistoryEntry, string | null][]
  children: ReactNode
}) {
  const queryClient = useQueryClient()
  useState(() => {
    for (const [version, text] of texts) {
      queryClient.setQueryData(['file-peek', repository.id, version.borg_id, path], { text })
    }
    return null
  })
  return <>{children}</>
}

const meta = {
  title: 'Components/Archives/FilePeekDialog',
  component: FilePeekDialog,
  args: {
    open: true,
    onClose: () => {},
    onRestore: () => {},
    repository,
    path,
    entry: newer,
    previous: null,
  },
} satisfies Meta<typeof FilePeekDialog>

export default meta
type Story = StoryObj<typeof meta>

export const View: Story = {
  decorators: [
    (Story) => (
      <Seeded texts={[[newer, newerText]]}>
        <Story />
      </Seeded>
    ),
  ],
}

export const Compare: Story = {
  args: { previous: older },
  decorators: [
    (Story) => (
      <Seeded
        texts={[
          [newer, newerText],
          [older, olderText],
        ]}
      >
        <Story />
      </Seeded>
    ),
  ],
}

export const NotText: Story = {
  decorators: [
    (Story) => (
      <Seeded texts={[[newer, null]]}>
        <Story />
      </Seeded>
    ),
  ],
}

export const Failed: Story = {
  args: { entry: entry({ borg_id: 'f'.repeat(64) }) },
}
