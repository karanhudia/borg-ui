import { describe, expect, it } from 'vitest'
import {
  PEEK_MAX_BYTES,
  decodePeekText,
  peekArchiveRef,
  peekState,
  previousVersions,
} from '../filePeek'
import type { HistoryEntry } from '../../../types/archives'

let nextId = 1
function entry(overrides: Partial<HistoryEntry> = {}): HistoryEntry {
  const id = nextId++
  return {
    archive_id: id,
    archive_name: `nightly-${id}`,
    borg_id: `ab12${id}`,
    series: 'nightly',
    start: `2026-09-0${id % 10}T02:00:00`,
    change: 'modified',
    size_before: 10,
    size_after: 20,
    mode_changed: false,
    owner_changed: false,
    ...overrides,
  }
}

const bytes = (values: number[]) => new Uint8Array(values).buffer

describe('peekState', () => {
  it('allows a version exactly at the cap', () => {
    expect(PEEK_MAX_BYTES).toBe(262144)
    expect(peekState(entry({ size_after: 262144 }))).toBe('ok')
  })

  it('blocks a version one byte over the cap', () => {
    expect(peekState(entry({ size_after: 262145 }))).toBe('too_large')
  })

  it('blocks a version with no recorded size', () => {
    expect(peekState(entry({ size_after: null }))).toBe('size_unknown')
  })

  it('offers nothing for removed and summary rows', () => {
    expect(peekState(entry({ change: 'removed' }))).toBe('none')
    expect(peekState(entry({ change: 'summary' }))).toBe('none')
  })
})

describe('previousVersions', () => {
  it('picks the nearest older added or modified entry of the same series', () => {
    const oldest = entry({ change: 'added', start: '2026-09-01T02:00:00' })
    const middle = entry({ start: '2026-09-02T02:00:00' })
    const newest = entry({ start: '2026-09-03T02:00:00' })
    expect(previousVersions([newest, oldest, middle]).get(newest.archive_id) ?? null).toBe(middle)
  })

  it('skips an entry of another series', () => {
    const own = entry({ start: '2026-09-01T02:00:00' })
    const other = entry({ series: 'weekly', start: '2026-09-02T02:00:00' })
    const newest = entry({ start: '2026-09-03T02:00:00' })
    expect(previousVersions([own, other, newest]).get(newest.archive_id) ?? null).toBe(own)
  })

  it('returns null for the oldest version', () => {
    const oldest = entry({ change: 'added', start: '2026-09-01T02:00:00' })
    const newest = entry({ start: '2026-09-02T02:00:00' })
    expect(previousVersions([oldest, newest]).get(oldest.archive_id) ?? null).toBeNull()
  })

  it('returns null when the file was removed in between', () => {
    const before = entry({ start: '2026-09-01T02:00:00' })
    const removed = entry({ change: 'removed', start: '2026-09-02T02:00:00' })
    const readded = entry({ change: 'added', start: '2026-09-03T02:00:00' })
    expect(previousVersions([before, removed, readded]).get(readded.archive_id) ?? null).toBeNull()
  })

  it('maps every version in one pass, the oldest to nothing', () => {
    const a = entry({ change: 'added', start: '2026-09-01T02:00:00' })
    const b = entry({ start: '2026-09-02T02:00:00' })
    const c = entry({ start: '2026-09-03T02:00:00' })
    const map = previousVersions([c, a, b])
    expect(map.get(c.archive_id)).toBe(b)
    expect(map.get(b.archive_id)).toBe(a)
    expect(map.has(a.archive_id)).toBe(false)
  })

  it('skips an older version that cannot be viewed (spec 6.10)', () => {
    const small = entry({ change: 'added', start: '2026-09-01T02:00:00', size_after: 20 })
    const big = entry({ start: '2026-09-02T02:00:00', size_after: 300000 })
    const unknown = entry({ start: '2026-09-03T02:00:00', size_after: null })
    const newest = entry({ start: '2026-09-04T02:00:00', size_after: 20 })
    expect(previousVersions([small, big, unknown, newest]).get(newest.archive_id)).toBe(small)
  })

  it('still stops at a removal behind a skipped version', () => {
    const small = entry({ change: 'added', start: '2026-09-01T02:00:00', size_after: 20 })
    const removed = entry({ change: 'removed', start: '2026-09-02T02:00:00' })
    const big = entry({ change: 'added', start: '2026-09-03T02:00:00', size_after: 300000 })
    const newest = entry({ start: '2026-09-04T02:00:00', size_after: 20 })
    expect(previousVersions([small, removed, big, newest]).has(newest.archive_id)).toBe(false)
  })

  it('breaks a start tie by the smaller archive id', () => {
    const first = entry({ start: '2026-09-01T02:00:00' })
    const second = entry({ start: '2026-09-01T02:00:00' })
    expect(previousVersions([second, first]).get(second.archive_id) ?? null).toBe(first)
  })
})

describe('peekArchiveRef', () => {
  it('addresses a Borg 2 archive by id', () => {
    const e = entry({ borg_id: 'ab12cd' })
    expect(peekArchiveRef({ borg_version: 2 }, e)).toBe('aid:ab12cd')
  })

  it('addresses a Borg 1 archive by name', () => {
    const e = entry({ archive_name: 'nightly-7' })
    expect(peekArchiveRef({ borg_version: 1 }, e)).toBe('nightly-7')
    expect(peekArchiveRef({}, e)).toBe('nightly-7')
  })
})

describe('decodePeekText', () => {
  it('decodes UTF-8 text', () => {
    expect(decodePeekText(new TextEncoder().encode('hello\n').buffer)).toBe('hello\n')
  })

  it('treats a NUL byte as binary', () => {
    expect(decodePeekText(bytes([0x68, 0x00, 0x69]))).toBeNull()
  })

  it('treats invalid UTF-8 as binary', () => {
    expect(decodePeekText(bytes([0xff, 0xfe, 0x41]))).toBeNull()
  })

  it('treats UTF-16 text as binary', () => {
    expect(decodePeekText(bytes([0x68, 0x00, 0x69, 0x00]))).toBeNull()
  })

  it('decodes an empty file as empty text', () => {
    expect(decodePeekText(new ArrayBuffer(0))).toBe('')
  })
})

describe('canPeekPath', () => {
  it('rules out kinds that are never text, keeps text and unknown names', async () => {
    const { canPeekPath } = await import('../filePeek')
    expect(canPeekPath('home/alex/Pictures/passport-scan.jpg')).toBe(false)
    expect(canPeekPath('docs/report.PDF')).toBe(false)
    expect(canPeekPath('a/b.zip')).toBe(false)
    expect(canPeekPath('a/logo.svg')).toBe(true)
    expect(canPeekPath('a/data.csv')).toBe(true)
    expect(canPeekPath('etc/nginx/nginx.conf')).toBe(true)
    expect(canPeekPath('home/u/.bashrc')).toBe(true)
    expect(canPeekPath('Makefile')).toBe(true)
  })
})
