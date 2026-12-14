import { describe, expect, it, vi } from 'vitest'
import userEvent from '@testing-library/user-event'
import { renderWithProviders, screen } from '../../test/test-utils'
import RestoreWizard from '../RestoreWizard'
import type { Repository } from '@/types'

vi.mock('../../services/borgApi/client', () => ({
  BorgApiClient: vi.fn(function () {
    return { getArchiveContents: vi.fn().mockResolvedValue({ data: { items: [] } }) }
  }),
}))

vi.mock('../../services/api', () => ({
  sshKeysAPI: { getSSHConnections: vi.fn().mockResolvedValue({ data: { connections: [] } }) },
}))

const archive = { id: 'a1', name: 'archive-1' }

const openReviewStep = async (repository: Repository) => {
  const user = userEvent.setup()
  renderWithProviders(
    <RestoreWizard
      open
      onClose={vi.fn()}
      archive={archive}
      repository={repository}
      repositoryType={repository.repository_type || 'local'}
      onRestore={vi.fn()}
      initialSelectedPaths={['home/alex/docs']}
    />
  )

  await screen.findByRole('dialog')
  await user.click(screen.getByRole('button', { name: 'Next' }))
}

describe('RestoreWizard review destination for managed agents', () => {
  it('shows Borg UI Server on review for a local-server repository', async () => {
    await openReviewStep({
      id: 1,
      name: 'Server Repo',
      path: '/repo',
      borg_version: 1,
      executor_type: 'server',
      execution_target: 'local',
      storage_backend: 'local',
    } as Repository)

    expect(screen.getByText('Borg UI Server')).toBeInTheDocument()
  })

  it('names the managed agent on review for a managed-agent repository', async () => {
    await openReviewStep({
      id: 2,
      name: 'Agent Repo',
      path: '/var/backups/repo',
      borg_version: 1,
      executor_type: 'agent',
      execution_target: 'agent',
      storage_backend: 'agent_local',
      agent_machine_id: 31,
      agent_machine_name: 'workstation.local',
    } as Repository)

    expect(screen.getByText('Managed Agent: workstation.local')).toBeInTheDocument()
    expect(screen.queryByText('Borg UI Server')).not.toBeInTheDocument()
  })

  it('falls back to Agent #id when agent_machine_name is missing', async () => {
    await openReviewStep({
      id: 3,
      name: 'Unnamed Agent Repo',
      path: '/var/backups/repo',
      borg_version: 1,
      executor_type: 'agent',
      agent_machine_id: 31,
      agent_machine_name: null,
    } as Repository)

    expect(screen.getByText('Managed Agent: Agent #31')).toBeInTheDocument()
    expect(screen.queryByText('Borg UI Server')).not.toBeInTheDocument()
  })

  it('uses rclone_storage.agent_machine_name when present on an agent repository', async () => {
    await openReviewStep({
      id: 4,
      name: 'Agent Rclone Repo',
      path: 'rclone://remote/repo',
      repository_type: 'rclone',
      borg_version: 1,
      executor_type: 'agent',
      agent_machine_id: 44,
      agent_machine_name: null,
      rclone_storage: {
        repository_id: 4,
        backend: 'rclone',
        rclone_remote_id: 9,
        rclone_remote_path: 'remote/repo',
        sync_policy: 'after_success',
        sync_status: 'current',
        agent_machine_name: 'rclone-node.local',
      },
    } as Repository)

    expect(screen.getByText('Managed Agent: rclone-node.local')).toBeInTheDocument()
    expect(screen.queryByText('Borg UI Server')).not.toBeInTheDocument()
  })
})
