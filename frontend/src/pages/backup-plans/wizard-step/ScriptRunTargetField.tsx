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
  /** Shown in place of the help text when the stored choice can't be saved. */
  error?: string
  onChange: (value: BackupPlanScriptExecutionTarget) => void
  t: TFunction
}

/** Where a plan script runs: the Borg UI server or the plan's SSH source host. */
export function ScriptRunTargetField({
  value,
  hostLabel,
  error,
  onChange,
  t,
}: ScriptRunTargetFieldProps) {
  const labelId = useId()
  const helpId = useId()
  return (
    <FormControl error={Boolean(error)}>
      <FormLabel id={labelId}>{t('backupPlans.wizard.scripts.runOn')}</FormLabel>
      <RadioGroup
        row
        value={value}
        aria-labelledby={labelId}
        aria-invalid={Boolean(error)}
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
        {error || t('backupPlans.wizard.scripts.runOnHelp')}
      </FormHelperText>
    </FormControl>
  )
}
