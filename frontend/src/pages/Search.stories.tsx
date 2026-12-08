import { useEffect, type ReactNode } from 'react'
import type { Meta, StoryObj } from '@storybook/react-vite'
import MockAdapter from 'axios-mock-adapter'
import { Box } from '@mui/material'
import Search from './Search'
import api from '../services/api'
import type { UniversalSearchResponse } from '../types/archives'
import { storyResponse } from '../components/search/storyFixtures'
import { communitySystemInfo, proSystemInfo } from '../services/remoteBackends/planStoryFixtures'

function Mocks({ body, children }: { body: UniversalSearchResponse; children: ReactNode }) {
  useEffect(() => {
    const mock = new MockAdapter(api, { onNoMatch: 'passthrough' })
    mock.onGet('/search').reply(200, body)
    mock.onGet(/\/history/).reply((config) => [
      200,
      {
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
    return () => mock.restore()
  }, [body])
  return <Box sx={{ p: { xs: 1.5, md: 3 } }}>{children}</Box>
}

const meta = {
  title: 'Pages/Search',
  component: Search,
  parameters: {
    layout: 'fullscreen',
    systemInfo: proSystemInfo,
    router: { initialEntries: ['/search?q=invoice'] },
  },
  render: () => (
    <Mocks body={storyResponse}>
      <Search />
    </Mocks>
  ),
} satisfies Meta<typeof Search>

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
      <Search />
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
      <Search />
    </Mocks>
  ),
}

export const NoMatches: Story = {
  render: () => (
    <Mocks body={{ ...storyResponse, total_matches: 0, repositories: [] }}>
      <Search />
    </Mocks>
  ),
}

export const EmptyQuery: Story = {
  parameters: { router: { initialEntries: ['/search'] } },
}
