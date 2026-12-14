import { describe, expect, it } from 'vitest'
import { screen } from '@testing-library/react'
import { renderWithProviders } from '../../../test/test-utils'
import WizardStepRestoreReview from '../WizardStepRestoreReview'

describe('WizardStepRestoreReview', () => {
  it('shows the contents-only restore layout and exact destination path', () => {
    renderWithProviders(
      <WizardStepRestoreReview
        data={{
          destinationType: 'local',
          destinationConnectionId: '',
          restoreStrategy: 'custom',
          customPath: '/recovery/folder1/folder2',
          restoreLayout: 'contents_only',
        }}
        selectedFiles={[
          {
            path: 'home/username/folder1/folder2',
            type: 'directory',
            mode: '',
            user: '',
            group: '',
            size: 0,
            mtime: '',
            healthy: true,
          },
        ]}
        sshConnections={[]}
        archiveName="archive-1"
      />
    )

    expect(screen.getByText('Restore selected contents here')).toBeInTheDocument()
    expect(
      screen.getAllByText('/recovery/folder1/folder2', { exact: false }).length
    ).toBeGreaterThan(0)
    expect(
      screen.queryByText('/recovery/folder1/folder2/home/username/folder1/folder2')
    ).not.toBeInTheDocument()
  })

  it.each([
    [2, 'continue', 'Restore into existing files'],
    [2, 'refuse', 'Exact restore'],
    [1, 'refuse', 'Overwritten at the same path'],
  ] as const)(
    'names what happens to existing files (Borg %s, %s)',
    (borgVersion, existingFiles, label) => {
      renderWithProviders(
        <WizardStepRestoreReview
          data={{
            destinationType: 'local',
            destinationConnectionId: '',
            restoreStrategy: 'custom',
            customPath: '/recovery',
            restoreLayout: 'preserve_path',
            existingFiles,
          }}
          borgVersion={borgVersion}
          selectedFiles={[]}
          sshConnections={[]}
          archiveName="archive-1"
        />
      )

      expect(screen.getByText('Existing files')).toBeInTheDocument()
      expect(screen.getByText(label)).toBeInTheDocument()
    }
  )

  it('shows Borg UI Server for a local-server restore', () => {
    renderWithProviders(
      <WizardStepRestoreReview
        data={{
          destinationType: 'local',
          destinationConnectionId: '',
          restoreStrategy: 'original',
          customPath: '',
          restoreLayout: 'preserve_path',
        }}
        selectedFiles={[]}
        sshConnections={[]}
        archiveName="archive-1"
      />
    )

    expect(screen.getByText('Destination Type')).toBeInTheDocument()
    expect(screen.getByText('Borg UI Server')).toBeInTheDocument()
  })

  it('names the managed agent for a local restore on a managed-agent repository', () => {
    renderWithProviders(
      <WizardStepRestoreReview
        data={{
          destinationType: 'local',
          destinationConnectionId: '',
          restoreStrategy: 'original',
          customPath: '',
          restoreLayout: 'preserve_path',
        }}
        selectedFiles={[]}
        sshConnections={[]}
        archiveName="archive-1"
        isAgentRepository
        agentName="workstation.local"
      />
    )

    expect(screen.getByText('Managed Agent: workstation.local')).toBeInTheDocument()
    expect(screen.queryByText('Borg UI Server')).not.toBeInTheDocument()
  })

  it('falls back to Managed Agent when an agent repository has no agent name', () => {
    renderWithProviders(
      <WizardStepRestoreReview
        data={{
          destinationType: 'local',
          destinationConnectionId: '',
          restoreStrategy: 'original',
          customPath: '',
          restoreLayout: 'preserve_path',
        }}
        selectedFiles={[]}
        sshConnections={[]}
        archiveName="archive-1"
        isAgentRepository
        agentName="   "
      />
    )

    expect(screen.getByText('Managed Agent')).toBeInTheDocument()
    expect(screen.queryByText('Borg UI Server')).not.toBeInTheDocument()
  })

  it('keeps Remote Machine when restoring to an SSH destination', () => {
    renderWithProviders(
      <WizardStepRestoreReview
        data={{
          destinationType: 'ssh',
          destinationConnectionId: 7,
          restoreStrategy: 'custom',
          customPath: '/tmp/restore',
          restoreLayout: 'preserve_path',
        }}
        selectedFiles={[]}
        sshConnections={[
          {
            id: 7,
            host: 'backup.example.com',
            username: 'borg',
            port: 22,
            ssh_key_id: 1,
            status: 'connected',
          },
        ]}
        archiveName="archive-1"
        isAgentRepository
        agentName="workstation.local"
      />
    )

    expect(screen.getByText('Remote Machine')).toBeInTheDocument()
    expect(screen.queryByText('Managed Agent: workstation.local')).not.toBeInTheDocument()
  })
})
