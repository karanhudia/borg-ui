import type { SearchResult, UniversalSearchResponse } from '../../types/archives'

export function storyRow(path: string, extra: Partial<SearchResult> = {}): SearchResult {
  return {
    path,
    first_seen_archive_id: 3,
    first_seen: '2026-04-30T02:00:00Z',
    last_seen_archive_id: 12,
    last_seen: '2026-09-13T02:00:00Z',
    archive_count: 18,
    series: 'nightly',
    present_in_latest: true,
    restore_archive_id: 12,
    ...extra,
  }
}

export const storyResponse: UniversalSearchResponse = {
  query: 'invoice',
  detail_locked: false,
  total_matches: 42,
  total_capped: false,
  indexed_repositories: 3,
  repositories: [
    {
      id: 1,
      name: 'pi-kitchen',
      borg_version: 1,
      match_count: 18,
      match_count_capped: false,
      results: [
        storyRow('home/alex/docs/invoice-2024.pdf', { archive_count: 12 }),
        storyRow('home/alex/docs/invoice-2023.pdf', {
          present_in_latest: false,
          restore_archive_id: 11,
        }),
        storyRow('home/alex/docs/invoices/march-invoice.xlsx'),
        storyRow('home/alex/docs/invoices/april-invoice.xlsx'),
        storyRow('home/alex/docs/invoices/may-invoice.xlsx'),
      ],
    },
    {
      id: 2,
      name: 'truenas-vps',
      borg_version: 2,
      match_count: 21,
      match_count_capped: false,
      results: [storyRow('srv/billing/invoice-template.odt')],
    },
    {
      id: 3,
      name: 'pi-garage',
      borg_version: 1,
      match_count: 3,
      match_count_capped: false,
      results: [storyRow('home/alex/scans/invoice-tools.pdf')],
    },
  ],
  not_indexed: [
    { id: 4, name: 'pi-attic' },
    { id: 5, name: 'old-nas' },
  ],
  indexing: [],
  not_searched: [],
}
