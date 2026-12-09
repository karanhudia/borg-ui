import { Box, useMediaQuery, useTheme } from '@mui/material'
import { DiffEditor } from '@monaco-editor/react'
import { useTranslation } from 'react-i18next'

interface CodeDiffViewProps {
  /** The older text, shown on the left (or as deletions inline). */
  original: string
  /** The newer text. */
  modified: string
  /** The file's path: Monaco picks the language from its extension. */
  path: string
  height?: string
}

/** Read-only diff of two texts, side by side, inline on phones. */
export default function CodeDiffView({
  original,
  modified,
  path,
  height = '60vh',
}: CodeDiffViewProps) {
  const { t } = useTranslation()
  const theme = useTheme()
  const isPhone = useMediaQuery(theme.breakpoints.down('sm'))
  const file = path.split('/').filter(Boolean).pop() || 'file'
  return (
    <Box sx={{ border: 1, borderColor: 'divider', borderRadius: 1, overflow: 'hidden' }}>
      <DiffEditor
        height={height}
        original={original}
        modified={modified}
        originalModelPath={`original/${file}`}
        modifiedModelPath={`modified/${file}`}
        theme="vs-dark"
        options={{
          readOnly: true,
          domReadOnly: true,
          originalEditable: false,
          renderSideBySide: !isPhone,
          minimap: { enabled: false },
          fontSize: 13,
          scrollBeyondLastLine: false,
          automaticLayout: true,
          wordWrap: 'on',
        }}
        loading={
          // Visual capture waits for this to go away (scripts/snapshot-capture-config.mjs).
          <Box data-code-editor-loading sx={{ p: 2, backgroundColor: '#1e1e1e' }}>
            {t('codeEditor.loading')}
          </Box>
        }
      />
    </Box>
  )
}
