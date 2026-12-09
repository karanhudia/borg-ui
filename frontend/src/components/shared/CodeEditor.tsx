import { Box, Typography } from '@mui/material'
import Editor from '@monaco-editor/react'
import { useTranslation } from 'react-i18next'

interface CodeEditorProps {
  value: string
  /** Omit with `readOnly` to show text that cannot be edited. */
  onChange?: (value: string) => void
  readOnly?: boolean
  label?: string
  helperText?: string
  placeholder?: string
  height?: string
  language?: string
  /** A file path: with no `language`, Monaco picks one from its extension. */
  path?: string
}

export default function CodeEditor({
  value,
  onChange,
  label,
  helperText,
  placeholder: _placeholder = '#!/bin/bash\n',
  height = '180px',
  language,
  path,
  readOnly = false,
}: CodeEditorProps) {
  const { t } = useTranslation()
  return (
    <Box data-code-editor sx={{ mb: 2 }}>
      {label && (
        <Typography variant="subtitle2" sx={{ mb: 0.5, fontWeight: 500 }}>
          {label}
        </Typography>
      )}
      <Box
        sx={{
          border: '2px solid',
          borderColor: 'divider',
          borderRadius: 1,
          overflow: 'hidden',
          transition: 'border-color 0.2s',
          '&:hover': {
            borderColor: 'text.secondary',
          },
          '&:focus-within': {
            borderColor: 'primary.main',
          },
        }}
      >
        <Editor
          height={height}
          path={path}
          language={language ?? (path ? undefined : 'shell')}
          value={value || ''}
          onChange={(val) => onChange?.(val || '')}
          theme="vs-dark"
          options={{
            minimap: { enabled: false },
            fontSize: 13,
            lineNumbers: 'on',
            lineNumbersMinChars: 3,
            glyphMargin: false,
            folding: false,
            lineDecorationsWidth: 5,
            roundedSelection: false,
            scrollBeyondLastLine: false,
            readOnly,
            domReadOnly: readOnly,
            automaticLayout: true,
            tabSize: 2,
            wordWrap: 'on',
            wrappingIndent: 'indent',
            padding: { top: 8, bottom: 8 },
            suggest: {
              showKeywords: true,
              showSnippets: true,
            },
            quickSuggestions: {
              other: true,
              comments: true,
              strings: true,
            },
          }}
          loading={
            // Visual capture waits for this to go away (scripts/snapshot-capture-config.mjs).
            <Box data-code-editor-loading sx={{ p: 2, backgroundColor: '#1e1e1e' }}>
              {t('codeEditor.loading')}
            </Box>
          }
        />
      </Box>
      {helperText && (
        <Typography
          variant="caption"
          sx={{
            color: 'text.secondary',
            mt: 0.5,
            display: 'block',
          }}
        >
          {helperText}
        </Typography>
      )}
    </Box>
  )
}
