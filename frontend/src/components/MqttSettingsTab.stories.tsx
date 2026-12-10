import type { Meta, StoryObj } from '@storybook/react-vite'
import MqttSettingsTab from './MqttSettingsTab'
import { settingsAPI } from '../services/api'
import type { SystemSettings } from '../services/api'

const connectedSettings = {
  mqtt_enabled: true,
  mqtt_broker_url: 'mqtt.example.lan',
  mqtt_broker_port: 1883,
  mqtt_username: 'borg',
  mqtt_password_set: true,
  mqtt_client_id: 'borg-ui',
  mqtt_qos: 1,
  mqtt_tls_enabled: false,
  mqtt_tls_ca_cert: '',
  mqtt_tls_client_cert: '',
  mqtt_tls_client_key: '',
} as SystemSettings

const mockSettings = (settings: SystemSettings) => () => {
  const response = async () =>
    ({
      data: { settings },
      status: 200,
      statusText: 'OK',
      headers: {},
      config: {},
    }) as Awaited<ReturnType<typeof settingsAPI.getSystemSettings>>
  settingsAPI.getSystemSettings = response
  settingsAPI.updateSystemSettings = response
  return {}
}

const meta = {
  title: 'Components/MqttSettingsTab',
  component: MqttSettingsTab,
  parameters: {
    layout: 'fullscreen',
  },
} satisfies Meta<typeof MqttSettingsTab>

export default meta

type Story = StoryObj<typeof meta>

// Connection settings without a Retain toggle: state topics are always retained.
export const Enabled: Story = {
  loaders: [mockSettings(connectedSettings)],
}

export const Disabled: Story = {
  loaders: [mockSettings({ ...connectedSettings, mqtt_enabled: false })],
}
