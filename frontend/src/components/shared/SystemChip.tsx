import { Chip, Tooltip } from '@mui/material'
import { useTranslation } from 'react-i18next'

/** Marks the plan or repository Borg UI made to protect this machine. */
export function SystemChip({ systemRole }: { systemRole?: string | null }) {
  const { t } = useTranslation()
  if (!systemRole) return null
  return (
    <Tooltip title={t('systemChip.tooltip')} arrow>
      <Chip
        size="small"
        variant="outlined"
        label={t('systemChip.label')}
        sx={{ height: 18, fontSize: '0.65rem', '& .MuiChip-label': { px: 0.75 } }}
      />
    </Tooltip>
  )
}
