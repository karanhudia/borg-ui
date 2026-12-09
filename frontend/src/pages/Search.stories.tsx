import { useEffect, useState, type ReactNode } from 'react'
import type { Meta, StoryObj } from '@storybook/react-vite'
import MockAdapter from 'axios-mock-adapter'
import { Box } from '@mui/material'
import { SearchContent } from './Search'
import api from '../services/api'
import type { UniversalSearchResponse } from '../types/archives'
import { storyResponse } from '../components/search/storyFixtures'
import { communitySystemInfo, proSystemInfo } from '../services/remoteBackends/planStoryFixtures'

function Mocks({ body, children }: { body: UniversalSearchResponse; children: ReactNode }) {
  // Installed during the first render, not in an effect: the page's own
  // query starts in a child effect, which runs before this component's.
  const [mock] = useState(() => {
    const mock = new MockAdapter(api, { onNoMatch: 'passthrough' })
    mock.onGet('/search').reply(200, body)
    mock.onGet(/\/history/).reply((config) => [
      200,
      body.detail_locked
        ? {
            // Community: the counts and window, no versions.
            path: config.params?.path ?? '',
            entries: [],
            present: [],
            versions: 2,
            first_seen: '2026-04-30T02:00:00Z',
            last_seen: '2026-09-13T02:00:00Z',
            detail_locked: true,
            coverage: { indexed: 12, total: 12, exhausted: 0, capability: 'available' },
          }
        : {
            path: config.params?.path ?? '',
            entries: [
              {
                archive_id: 12,
                archive_name: 'nightly-2026-09-13',
                series: 'nightly',
                start: '2026-09-13T02:00:00Z',
                change: 'modified',
                size_before: 1_180_000,
                size_after: 1_240_000,
              },
              {
                archive_id: 3,
                archive_name: 'nightly-2026-04-30',
                series: 'nightly',
                start: '2026-04-30T02:00:00Z',
                change: 'added',
                size_before: null,
                size_after: 1_180_000,
              },
            ],
            present: [{ series: 'nightly', from_archive_id: 3, to_archive_id: 12 }],
            coverage: { indexed: 12, total: 12, exhausted: 0, capability: 'available' },
          },
    ])
    mock.onGet(/\/archives(\?|$)/).reply(200, { archives: [], series: [] })
    // Show all: the repository's own search route.
    mock.onGet(/\/repositories\/\d+\/search/).reply((config) => {
      const id = Number(/\/repositories\/(\d+)\//.exec(config.url ?? '')?.[1])
      return [
        200,
        {
          query: body.query,
          results: body.repositories.find((repo) => repo.id === id)?.results ?? [],
          truncated: false,
        },
      ]
    })
    return mock
  })
  useEffect(() => () => mock.restore(), [mock])
  return <Box sx={{ p: { xs: 1.5, md: 3 } }}>{children}</Box>
}

const meta = {
  title: 'Pages/Search',
  component: SearchContent,
  args: { canRestore: () => true },
  parameters: {
    layout: 'fullscreen',
    systemInfo: proSystemInfo,
    router: { initialEntries: ['/search?q=invoice'] },
  },
  render: () => (
    <Mocks body={storyResponse}>
      <SearchContent canRestore={() => true} />
    </Mocks>
  ),
} satisfies Meta<typeof SearchContent>

export default meta
type Story = StoryObj<typeof meta>

export const Results: Story = {}

export const Community: Story = {
  parameters: { systemInfo: communitySystemInfo },
  render: () => (
    <Mocks
      body={{
        ...storyResponse,
        detail_locked: true,
        repositories: storyResponse.repositories.map((repo, i) => ({
          ...repo,
          results: i === 0 ? repo.results.slice(0, 2) : i === 1 ? repo.results : [],
        })),
      }}
    >
      <SearchContent canRestore={() => true} />
    </Mocks>
  ),
}

// A broad term past the read budget: floors, and a repository never reached.
export const Capped: Story = {
  render: () => (
    <Mocks
      body={{
        ...storyResponse,
        total_matches: 500,
        total_capped: true,
        repositories: storyResponse.repositories.map((repo) => ({
          ...repo,
          match_count_capped: true,
        })),
        not_searched: [{ id: 6, name: 'photos' }],
      }}
    >
      <SearchContent canRestore={() => true} />
    </Mocks>
  ),
}

export const NoMatches: Story = {
  render: () => (
    <Mocks body={{ ...storyResponse, total_matches: 0, repositories: [] }}>
      <SearchContent canRestore={() => true} />
    </Mocks>
  ),
}

export const EmptyQuery: Story = {
  parameters: { router: { initialEntries: ['/search'] } },
}
