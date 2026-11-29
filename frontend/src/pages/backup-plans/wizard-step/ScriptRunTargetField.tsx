import {
  FormControl,
  FormControlLabel,
  FormHelperText,
  FormLabel,
  Radio,
  RadioGroup,
} from '@mui/material'
import type { TFunction } from 'i18next'
import { useId } from 'react'

import type { BackupPlanScriptExecutionTarget } from '../../../types'

interface ScriptRunTargetFieldProps {
  value: BackupPlanScriptExecutionTarget
  /** The plan's single remote SSH host, shown as `user@host:port`. */
  hostLabel: string
  onChange: (value: BackupPlanScriptExecutionTarget) => void
  t: TFunction
}

/** Where a plan script runs: the Borg UI server or the plan's SSH source host. */
export function ScriptRunTargetField({ value, hostLabel, onChange, t }: ScriptRunTargetFieldProps) {
  const helpId = useId()
  return (
    <FormControl>
      <FormLabel>{t('backupPlans.wizard.scripts.runOn')}</FormLabel>
      <RadioGroup
        row
        value={value}
        aria-describedby={helpId}
        onChange={(event) => onChange(event.target.value as BackupPlanScriptExecutionTarget)}
      >
        <FormControlLabel
          value="server"
          control={<Radio size="small" />}
          label={t('backupPlans.wizard.scripts.runOnServer')}
        />
        <FormControlLabel value="source" control={<Radio size="small" />} label={hostLabel} />
      </RadioGroup>
      <FormHelperText id={helpId} sx={{ mx: 0 }}>
        {t('backupPlans.wizard.scripts.runOnHelp')}
      </FormHelperText>
    </FormControl>
  )
}
