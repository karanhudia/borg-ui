import { Box, Button, Stack, Typography } from '@mui/material'
import { alpha } from '@mui/material/styles'
import { useTranslation } from 'react-i18next'
import { Cloud, HardDrive, Server, ShieldAlert } from 'lucide-react'
import { useT } from './tokens'

export interface ThisMachineNudgeProps {
  inDataVolume: boolean
  canManage: boolean
  onAddDisk: () => void
  onAddServer: () => void
  onCopyToCloud: () => void
  /** No repository of its own to copy to the cloud. */
  copyToCloudDisabled?: boolean
  onDismiss: () => void
}

/** Shown while every copy of This machine is on the disk it protects. */
export function ThisMachineNudge({
  inDataVolume,
  canManage,
  onAddDisk,
  onAddServer,
  onCopyToCloud,
  copyToCloudDisabled = false,
  onDismiss,
}: ThisMachineNudgeProps) {
  const T = useT()
  const { t } = useTranslation()
  const actions = [
    { label: t('dashboard.thisMachine.addDisk'), icon: HardDrive, onClick: onAddDisk },
    { label: t('dashboard.thisMachine.addServer'), icon: Server, onClick: onAddServer },
    {
      label: t('dashboard.thisMachine.copyToCloud'),
      icon: Cloud,
      onClick: onCopyToCloud,
      disabled: copyToCloudDisabled,
    },
  ]
  return (
    <Box
      sx={{
        border: `1px solid ${alpha(T.amber, 0.35)}`,
        bgcolor: T.amberDim,
        borderRadius: '10px',
        p: 1.5,
      }}
    >
      <Stack direction="row" spacing={1} sx={{ alignItems: 'flex-start' }}>
        <Box sx={{ color: T.amber, display: 'flex', pt: '2px' }}>
          <ShieldAlert size={16} aria-hidden />
        </Box>
        <Typography sx={{ fontSize: '0.8125rem', color: T.textPrimary, lineHeight: 1.5 }}>
          {t(
            inDataVolume
              ? 'dashboard.thisMachine.nudgeDataVolume'
              : 'dashboard.thisMachine.nudgeSameDisk'
          )}
        </Typography>
      </Stack>
      {canManage && (
        <Stack
          direction="row"
          sx={{ flexWrap: 'wrap', gap: 1, mt: 1.25, pl: { sm: 3 }, alignItems: 'center' }}
        >
          {actions.map(({ label, icon: Icon, onClick, disabled }) => (
            <Button
              key={label}
              size="small"
              variant="outlined"
              color="inherit"
              startIcon={<Icon size={14} aria-hidden />}
              onClick={onClick}
              disabled={disabled}
              sx={{
                minHeight: 36,
                textTransform: 'none',
                borderColor: T.border,
                color: T.textPrimary,
                bgcolor: 'background.paper',
              }}
            >
              {label}
            </Button>
          ))}
          <Button
            size="small"
            color="inherit"
            onClick={onDismiss}
            sx={{ minHeight: 36, textTransform: 'none', color: T.textMuted }}
          >
            {t('dashboard.thisMachine.remindLater')}
          </Button>
        </Stack>
      )}
    </Box>
  )
}
