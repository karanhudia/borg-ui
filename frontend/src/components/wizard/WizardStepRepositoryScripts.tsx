import { useState } from 'react'
import { useTranslation } from 'react-i18next'
import { Box, Typography } from '@mui/material'
import RepositoryScriptsSection from '../RepositoryScriptsSection'
import ScriptEditorDialog from '../ScriptEditorDialog'

type OnFailureMode = 'fail' | 'continue' | 'skip'

export interface RepositoryScriptsStepData {
  preBackupScript: string
  postBackupScript: string
  preHookTimeout: number
  postHookTimeout: number
  hookFailureMode: OnFailureMode
}

interface WizardStepRepositoryScriptsProps {
  repositoryId?: number | null
  data: RepositoryScriptsStepData
  onChange: (data: Partial<RepositoryScriptsStepData>) => void
  /** An agent repository runs only scripts its agent publishes. */
  agentRepository?: boolean
}

export default function WizardStepRepositoryScripts({
  repositoryId,
  data,
  onChange,
  agentRepository = false,
}: WizardStepRepositoryScriptsProps) {
  const { t } = useTranslation()
  const [editing, setEditing] = useState<'pre' | 'post' | null>(null)

  return (
    <Box sx={{ display: 'flex', flexDirection: 'column', gap: 2 }}>
      <Typography variant="body2" sx={{ color: 'text.secondary' }}>
        {t(
          agentRepository
            ? 'advancedRepositoryOptions.agentScriptsHint'
            : 'advancedRepositoryOptions.scriptsHint'
        )}
      </Typography>

      <RepositoryScriptsSection
        repositoryId={repositoryId}
        preBackupScript={data.preBackupScript}
        postBackupScript={data.postBackupScript}
        onPreBackupScriptChange={(preBackupScript) => onChange({ preBackupScript })}
        onPostBackupScriptChange={(postBackupScript) => onChange({ postBackupScript })}
        preHookTimeout={data.preHookTimeout}
        postHookTimeout={data.postHookTimeout}
        hookFailureMode={data.hookFailureMode}
        onOpenPreScriptDialog={() => setEditing('pre')}
        onOpenPostScriptDialog={() => setEditing('post')}
        agentRepository={agentRepository}
      />

      <ScriptEditorDialog
        open={editing === 'pre'}
        onClose={() => setEditing(null)}
        title={t('advancedRepositoryOptions.preBackupScript')}
        value={data.preBackupScript}
        onChange={(preBackupScript) => onChange({ preBackupScript })}
        placeholder="#!/bin/bash&#10;echo 'Pre-backup hook started'&#10;wakeonlan AA:BB:CC:DD:EE:FF&#10;sleep 60"
        timeout={data.preHookTimeout}
        onTimeoutChange={(preHookTimeout) => onChange({ preHookTimeout })}
        onFailureMode={data.hookFailureMode}
        onFailureModeChange={(hookFailureMode) => onChange({ hookFailureMode })}
        showContinueOnFailure={true}
        repositoryId={repositoryId}
      />

      <ScriptEditorDialog
        open={editing === 'post'}
        onClose={() => setEditing(null)}
        title={t('advancedRepositoryOptions.postBackupScript')}
        value={data.postBackupScript}
        onChange={(postBackupScript) => onChange({ postBackupScript })}
        placeholder="#!/bin/bash&#10;echo 'Post-backup hook completed'&#10;ssh nas@192.168.1.100 'sudo poweroff'"
        timeout={data.postHookTimeout}
        onTimeoutChange={(postHookTimeout) => onChange({ postHookTimeout })}
        showContinueOnFailure={false}
        repositoryId={repositoryId}
      />
    </Box>
  )
}
