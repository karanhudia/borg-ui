import { describe, it, expect, vi } from 'vitest'
import { render, screen } from '@testing-library/react'
import { useMediaQuery } from '@mui/material'
import CodeDiffView from '../CodeDiffView'
import CodeEditor from '../CodeEditor'

vi.mock('@mui/material', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@mui/material')>()
  return { ...actual, useMediaQuery: vi.fn() }
})

vi.mock('@monaco-editor/react', () => ({
  default: (props: {
    value: string
    path?: string
    language?: string
    options: { readOnly: boolean }
  }) => (
    <pre
      data-testid="editor"
      data-readonly={String(props.options.readOnly)}
      data-path={props.path}
      data-language={String(props.language)}
    >
      {props.value}
    </pre>
  ),
  DiffEditor: (props: {
    original: string
    modified: string
    originalModelPath: string
    options: { readOnly: boolean; renderSideBySide: boolean }
  }) => (
    <div
      data-testid="diff"
      data-original={props.original}
      data-modified={props.modified}
      data-path={props.originalModelPath}
      data-readonly={String(props.options.readOnly)}
      data-side-by-side={String(props.options.renderSideBySide)}
    />
  ),
}))

const mockUseMediaQuery = vi.mocked(useMediaQuery)

describe('CodeDiffView', () => {
  it('hands both versions to a read-only diff editor', () => {
    mockUseMediaQuery.mockReturnValue(false)
    render(<CodeDiffView original={'a: 1\n'} modified={'a: 2\n'} path="/srv/app/compose.yml" />)
    const diff = screen.getByTestId('diff')
    expect(diff.dataset.original).toBe('a: 1\n')
    expect(diff.dataset.modified).toBe('a: 2\n')
    expect(diff.dataset.readonly).toBe('true')
    expect(diff.dataset.path).toContain('compose.yml')
    expect(diff.dataset.sideBySide).toBe('true')
  })

  it('shows the diff inline on phones', () => {
    mockUseMediaQuery.mockReturnValue(true)
    render(<CodeDiffView original="x" modified="y" path="notes.txt" />)
    expect(screen.getByTestId('diff').dataset.sideBySide).toBe('false')
  })
})

describe('CodeEditor read-only', () => {
  it('renders without an onChange and marks the editor read-only', () => {
    render(<CodeEditor value="echo hi" readOnly />)
    expect(screen.getByTestId('editor').dataset.readonly).toBe('true')
  })
  it('lets Monaco pick the language from a path', () => {
    render(<CodeEditor value="a: 1" readOnly path="peek/compose.yml" />)
    const editor = screen.getByTestId('editor')
    expect(editor.dataset.path).toBe('peek/compose.yml')
    expect(editor.dataset.language).toBe('undefined')
  })

  it('keeps shell as the default language without a path', () => {
    render(<CodeEditor value="echo hi" onChange={() => {}} />)
    expect(screen.getByTestId('editor').dataset.language).toBe('shell')
  })
})
