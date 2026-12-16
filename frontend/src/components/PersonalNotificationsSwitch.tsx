import { useTranslation } from 'react-i18next'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { FormControlLabel, Switch, Typography } from '@mui/material'
import { toast } from 'react-hot-toast'
import { settingsAPI } from '../services/api'
import SettingsCard from './SettingsCard'
import NotificationsLoadError from './NotificationsLoadError'

/** Admin switch that lets every user add their own notification services. */
export default function PersonalNotificationsSwitch() {
  const { t } = useTranslation()
  const queryClient = useQueryClient()
  const { data, isError, refetch } = useQuery({
    queryKey: ['systemSettings'],
    queryFn: async () => (await settingsAPI.getSystemSettings()).data,
  })
  const enabled = !!data?.settings?.personal_notifications_enabled

  const mutation = useMutation({
    mutationFn: (value: boolean) =>
      settingsAPI.updateSystemSettings({ personal_notifications_enabled: value }),
    onSuccess: (_response, value) => {
      toast.success(t('notifications.personalSwitch.saved'))
      // The saved value stands even if the refetch below fails.
      queryClient.setQueryData(['systemSettings'], (old: typeof data) =>
        old ? { ...old, settings: { ...old.settings, personal_notifications_enabled: value } } : old
      )
      return queryClient.invalidateQueries({ queryKey: ['systemSettings'] })
    },
    onError: () => toast.error(t('notifications.personalSwitch.failed')),
  })

  return (
    <SettingsCard sx={{ mb: 3 }}>
      {isError && !data && <NotificationsLoadError onRetry={() => refetch()} />}
      <FormControlLabel
        control={
          <Switch
            checked={mutation.isPending ? !!mutation.variables : enabled}
            disabled={!data || mutation.isPending}
            onChange={(event) => mutation.mutate(event.target.checked)}
          />
        }
        label={t('notifications.personalSwitch.label')}
      />
      <Typography variant="body2" sx={{ color: 'text.secondary', pl: 6 }}>
        {t('notifications.personalSwitch.helper')}
      </Typography>
    </SettingsCard>
  )
}
