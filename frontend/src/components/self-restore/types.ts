export interface RestorableArchive {
  repository_index: number
  /** The repository it was listed from; the restore checks it is the same. */
  repository_path?: string
  archive: string
  created_at: string
  borg_ui_version: string
  alembic_revision: string
  compatible: boolean
  reason_key: string | null
  reason_params: Record<string, string>
}

/** Where the backups come from: a kit, a repository typed in, or this machine. */
export type RestoreSource =
  | { kind: 'kit'; file: File | null; code: string }
  | { kind: 'manual'; path: string; passphrase: string }
  | { kind: 'this_machine' }

export function sourceReady(source: RestoreSource): boolean {
  if (source.kind === 'kit') return Boolean(source.file && source.code.trim())
  if (source.kind === 'manual') return Boolean(source.path.trim())
  return true
}

export function sourceForm(source: RestoreSource, extra: Record<string, string> = {}): FormData {
  const form = new FormData()
  if (source.kind === 'kit' && source.file) {
    form.append('kit', source.file)
    form.append('code', source.code)
  } else if (source.kind === 'manual') {
    form.append('path', source.path.trim())
    form.append('passphrase', source.passphrase)
  } else if (source.kind === 'this_machine') {
    form.append('this_machine', 'true')
  }
  Object.entries(extra).forEach(([key, value]) => form.append(key, value))
  return form
}
