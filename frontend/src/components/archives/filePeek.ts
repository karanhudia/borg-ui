import type { Repository } from '../../types'
import type { HistoryEntry } from '../../types/archives'
import { getBorgVersion } from '../../utils/repoCapabilities'
import { fileKindFor, type FileKind } from '../fileTypeStyle'

/** Largest version the history pane offers to view or compare (spec 6.10). */
export const PEEK_MAX_BYTES = 256 * 1024

/** Why a version that exists cannot be viewed. */
export type PeekBlock = 'too_large' | 'size_unknown'

/** What the peek needs from a repository: its id and how to reach it. */
export type PeekRepository = Pick<Repository, 'id'> &
  Partial<Pick<Repository, 'borg_version' | 'execution_target'>>

// Kinds whose bytes are never readable text. SVG is XML and CSV is plain
// text, so those two stay viewable despite their kind.
const BINARY_KINDS = new Set<FileKind>(['image', 'video', 'audio', 'archive', 'document', 'sheet'])

/** Whether the peek can ever show this path as text: an image or a PDF has
 *  no View button at all rather than one that ends in "cannot be shown". */
export function canPeekPath(path: string): boolean {
  const name = path.split('/').pop() ?? path
  if (/\.(svg|csv)$/i.test(name)) return true
  return !BINARY_KINDS.has(fileKindFor(name, 'file'))
}

export const hasContent = (entry: HistoryEntry) =>
  entry.change === 'added' || entry.change === 'modified'

export function peekState(entry: HistoryEntry): 'ok' | PeekBlock | 'none' {
  if (!hasContent(entry)) return 'none'
  if (entry.size_after == null) return 'size_unknown'
  return entry.size_after > PEEK_MAX_BYTES ? 'too_large' : 'ok'
}

const olderThan = (a: HistoryEntry, b: HistoryEntry) =>
  a.start < b.start || (a.start === b.start && a.archive_id < b.archive_id)

/** For each version, the nearest older version of its series that can itself
 *  be viewed (spec 6.10), in one pass over the history. Versions over the cap
 *  are skipped; a removal (or a summary row) ends the chain, since "previous"
 *  across a gap would mislead. */
export function previousVersions(entries: HistoryEntry[]): Map<number, HistoryEntry> {
  const result = new Map<number, HistoryEntry>()
  const lastViewable = new Map<string, HistoryEntry>()
  for (const entry of [...entries].sort((a, b) => (olderThan(a, b) ? -1 : 1))) {
    if (!hasContent(entry)) {
      lastViewable.delete(entry.series)
      continue
    }
    const last = lastViewable.get(entry.series)
    if (last) result.set(entry.archive_id, last)
    if (peekState(entry) === 'ok') lastViewable.set(entry.series, entry)
  }
  return result
}

/** The archive reference the download route expects, as ArchiveFilesTab
 *  builds it: Borg 2 names repeat across series, so it goes by id. */
export function peekArchiveRef(repository: { borg_version?: number }, entry: HistoryEntry): string {
  return getBorgVersion(repository) === 2 ? `aid:${entry.borg_id}` : entry.archive_name
}

/** The file as text, or null when it is not UTF-8 text. */
export function decodePeekText(buffer: ArrayBuffer): string | null {
  if (new Uint8Array(buffer, 0, Math.min(buffer.byteLength, 8192)).includes(0)) return null
  try {
    return new TextDecoder('utf-8', { fatal: true }).decode(buffer)
  } catch {
    return null
  }
}
