import { useEffect, useState, type ReactNode } from 'react'
import type { Meta, StoryObj } from '@storybook/react-vite'
import MockAdapter from 'axios-mock-adapter'
import NotificationsTab from './NotificationsTab'
import api from '../services/api'

const service = {
  id: 1,
  name: 'Team ntfy',
  service_url: 'ntfy://backups-team',
  enabled: true,
  title_prefix: null,
  include_job_name_in_title: false,
  notify_on_backup_start: false,
  notify_on_backup_success: false,
  notify_on_backup_warning: true,
  notify_on_backup_failure: true,
  notify_on_restore_success: false,
  notify_on_restore_failure: true,
  notify_on_check_success: false,
  notify_on_check_failure: true,
  notify_on_restore_check_success: false,
  notify_on_restore_check_failure: true,
  notify_on_schedule_failure: true,
  notify_on_stale_backup: false,
  notify_on_backup_report: true,
  monitor_all_repositories: false,
  repositories: [{ id: 1, name: 'Photos' }],
  created_at: '2026-12-01T09:00:00Z',
  updated_at: '2026-12-01T09:00:00Z',
  last_used_at: '2026-12-15T07:30:00Z',
}

function Mocked({
  children,
  switchOn,
  settingsFail = false,
}: {
  children: ReactNode
  switchOn: boolean
  settingsFail?: boolean
}) {
  const [ready, setReady] = useState(false)
  useEffect(() => {
    const mock = new MockAdapter(api)
    if (settingsFail) mock.onGet('/settings/system').reply(500)
    else
      mock.onGet('/settings/system').reply(200, {
        settings: { personal_notifications_enabled: switchOn },
      })
    mock.onGet('/notifications').reply(200, [{ ...service, id: 2, name: 'Ops mailbox' }])
    mock.onGet('/personal-notifications').reply(200, [service])
    mock.onGet('/repositories/').reply(200, { repositories: [{ id: 1, name: 'Photos' }] })
    mock.onGet('/settings/permissions/me').reply(200, [])
    mock.onAny().reply(200, {})
    setReady(true)
    return () => mock.restore()
  }, [switchOn, settingsFail])
  return ready ? <>{children}</> : null
}

const meta = {
  title: 'Components/NotificationsTab',
  component: NotificationsTab,
  parameters: { layout: 'padded' },
} satisfies Meta<typeof NotificationsTab>

export default meta

type Story = StoryObj<typeof meta>

// System > Notifications: instance services plus the admin switch.
export const Instance: Story = {
  render: () => (
    <Mocked switchOn={false}>
      <NotificationsTab />
    </Mocked>
  ),
}

// Personal > Notifications with the switch on.
export const Personal: Story = {
  render: () => (
    <Mocked switchOn>
      <NotificationsTab scope="personal" />
    </Mocked>
  ),
}

// Switch off: services added earlier stay listed with only Delete; adding is gone.
export const PersonalSwitchedOff: Story = {
  render: () => (
    <Mocked switchOn={false}>
      <NotificationsTab scope="personal" />
    </Mocked>
  ),
}

// The settings read failed: an error with a retry, not a silent missing Add.
export const PersonalSettingsLoadFailed: Story = {
  render: () => (
    <Mocked switchOn={false} settingsFail>
      <NotificationsTab scope="personal" />
    </Mocked>
  ),
}
