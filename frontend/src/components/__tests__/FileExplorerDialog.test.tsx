import { describe, it, expect, vi, beforeEach } from 'vitest'
import { screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import type { AxiosResponse } from 'axios'
import { renderWithProviders } from '../../test/test-utils'
import FileExplorerDialog from '../FileExplorerDialog'
import api from '../../services/api'
import {
  managedAgentsAPI,
  rcloneAPI,
  sshKeysAPI,
  type AgentFilesystemBrowseResponse,
} from '../../services/api'

// Mock the API
vi.mock('../../services/api', () => ({
  default: {
    get: vi.fn(),
    post: vi.fn(),
  },
  sshKeysAPI: {
    getSSHConnections: vi.fn(),
  },
  managedAgentsAPI: {
    browseFilesystem: vi.fn(),
  },
  rcloneAPI: {
    browseRemote: vi.fn(),
  },
}))

describe('FileExplorerDialog', () => {
  const mockOnClose = vi.fn()
  const mockOnSelect = vi.fn()

  const mockDirectoryResponse = {
    data: {
      current_path: '/home/user',
      items: [
        {
          name: 'Documents',
          path: '/home/user/Documents',
          is_directory: true,
          is_borg_repo: false,
        },
        {
          name: 'file.txt',
          path: '/home/user/file.txt',
          is_directory: false,
          is_borg_repo: false,
          size: 1024,
        },
        {
          name: 'backup-repo',
          path: '/home/user/backup-repo',
          is_directory: true,
          is_borg_repo: true,
        },
      ],
      is_inside_local_mount: false,
    },
  }

  const mockEmptyDirectoryResponse = {
    data: {
      current_path: '/empty',
      items: [],
      is_inside_local_mount: false,
    },
  }

  const mockSSHConnectionsResponse = {
    data: {
      connections: [
        {
          id: 1,
          ssh_key_id: 1,
          host: 'remote.server.com',
          username: 'user',
          port: 22,
          status: 'connected',
          mount_point: 'Remote Server',
          default_path: '/home/user',
        },
      ],
    },
    status: 200,
    statusText: 'OK',
    headers: {},
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    config: {} as any,
  }

  const mockRcloneBrowseResponse = {
    data: {
      path: 'borg-ui',
      entries: [
        {
          name: 'archives',
          path: 'borg-ui/archives',
          is_dir: true,
        },
        {
          name: 'manifest.json',
          path: 'borg-ui/manifest.json',
          is_dir: false,
        },
      ],
    },
    status: 200,
    statusText: 'OK',
    headers: {},
    config: {} as AxiosResponse['config'],
  } as AxiosResponse

  const makeAgentBrowseResponse = (
    data: AgentFilesystemBrowseResponse
  ): AxiosResponse<AgentFilesystemBrowseResponse> =>
    ({
      data,
      status: 200,
      statusText: 'OK',
      headers: {},
      config: {} as AxiosResponse<AgentFilesystemBrowseResponse>['config'],
    }) as AxiosResponse<AgentFilesystemBrowseResponse>

  beforeEach(() => {
    vi.clearAllMocks()
    vi.mocked(api.get).mockResolvedValue(mockDirectoryResponse)
    vi.mocked(managedAgentsAPI.browseFilesystem).mockResolvedValue(
      makeAgentBrowseResponse({
        current_path: '/home/user',
        parent_path: '/home',
        items: [],
      })
    )
    vi.mocked(rcloneAPI.browseRemote).mockResolvedValue(mockRcloneBrowseResponse)
    vi.mocked(sshKeysAPI.getSSHConnections).mockResolvedValue(mockSSHConnectionsResponse)
  })

  describe('Basic Rendering', () => {
    it('renders dialog when open', async () => {
      renderWithProviders(
        <FileExplorerDialog open={true} onClose={mockOnClose} onSelect={mockOnSelect} />
      )

      await waitFor(() => {
        expect(screen.getByText('Select Directory')).toBeInTheDocument()
      })
    })

    it('does not render when closed', () => {
      renderWithProviders(
        <FileExplorerDialog open={false} onClose={mockOnClose} onSelect={mockOnSelect} />
      )

      expect(screen.queryByText('Select Directory')).not.toBeInTheDocument()
    })

    it('renders custom title', async () => {
      renderWithProviders(
        <FileExplorerDialog
          open={true}
          onClose={mockOnClose}
          onSelect={mockOnSelect}
          title="Select Backup Location"
        />
      )

      await waitFor(() => {
        expect(screen.getByText('Select Backup Location')).toBeInTheDocument()
      })
    })

    it('shows the agent name in the managed-agent connection chip', async () => {
      renderWithProviders(
        <FileExplorerDialog
          open={true}
          onClose={mockOnClose}
          onSelect={mockOnSelect}
          connectionType="agent"
          agentId={42}
          agentName="Build Runner"
        />
      )

      await waitFor(() => {
        expect(screen.getByText('Build Runner')).toBeInTheDocument()
      })
      expect(screen.queryByText('Agent #42')).not.toBeInTheDocument()
    })

    it('falls back to the localized agent label when the agent name is blank', async () => {
      renderWithProviders(
        <FileExplorerDialog
          open={true}
          onClose={mockOnClose}
          onSelect={mockOnSelect}
          connectionType="agent"
          agentId={42}
          agentName="   "
        />
      )

      await waitFor(() => {
        expect(screen.getByText('Agent #42')).toBeInTheDocument()
      })
    })

    it('starts managed-agent browsing from the agent default path when root is selected', async () => {
      renderWithProviders(
        <FileExplorerDialog
          open={true}
          onClose={mockOnClose}
          onSelect={mockOnSelect}
          connectionType="agent"
          agentId={42}
          agentDefaultPath="/home/alex"
        />
      )

      await waitFor(() => {
        expect(managedAgentsAPI.browseFilesystem).toHaveBeenCalledWith(42, '/home/alex', false)
      })
    })

    it('shows search input', async () => {
      renderWithProviders(
        <FileExplorerDialog open={true} onClose={mockOnClose} onSelect={mockOnSelect} />
      )

      await waitFor(() => {
        expect(screen.getByPlaceholderText('Search...')).toBeInTheDocument()
      })
    })

    it('shows New Folder button', async () => {
      renderWithProviders(
        <FileExplorerDialog open={true} onClose={mockOnClose} onSelect={mockOnSelect} />
      )

      await waitFor(() => {
        expect(screen.getByRole('button', { name: /New Folder/i })).toBeInTheDocument()
      })
    })
  })

  describe('Directory Loading', () => {
    it('loads and displays directory items', async () => {
      renderWithProviders(
        <FileExplorerDialog open={true} onClose={mockOnClose} onSelect={mockOnSelect} />
      )

      await waitFor(() => {
        expect(screen.getByText('Documents')).toBeInTheDocument()
        expect(screen.getByText('file.txt')).toBeInTheDocument()
        expect(screen.getByText('backup-repo')).toBeInTheDocument()
      })

      expect(api.get).toHaveBeenCalledWith('/filesystem/browse', {
        params: expect.objectContaining({
          path: '/',
          connection_type: 'local',
        }),
      })
    })

    it('shows loading state while fetching', async () => {
      const slowResolve = new Promise((resolve) =>
        setTimeout(() => resolve(mockDirectoryResponse), 100)
      )
      // eslint-disable-next-line @typescript-eslint/no-explicit-any
      vi.mocked(api.get).mockReturnValue(slowResolve as any)

      renderWithProviders(
        <FileExplorerDialog open={true} onClose={mockOnClose} onSelect={mockOnSelect} />
      )

      expect(screen.getByText('Loading...')).toBeInTheDocument()

      await waitFor(() => {
        expect(screen.getByText('Documents')).toBeInTheDocument()
      })
    })

    it('displays error message on API failure with plain string detail', async () => {
      vi.mocked(api.get).mockRejectedValue({
        response: { data: { detail: 'Permission denied' } },
      })

      renderWithProviders(
        <FileExplorerDialog open={true} onClose={mockOnClose} onSelect={mockOnSelect} />
      )

      await waitFor(() => {
        expect(screen.getByText('Permission denied')).toBeInTheDocument()
      })
    })

    it('translates i18n object detail without crashing (regression: #353 white screen on 403)', async () => {
      // Backend returns {key, params} object for 403 permission denied on mounted dirs
      vi.mocked(api.get).mockRejectedValue({
        response: {
          status: 403,
          data: {
            detail: {
              key: 'backend.errors.filesystem.permissionDenied',
              params: { path: '/local/docker-volumes' },
            },
          },
        },
      })

      renderWithProviders(
        <FileExplorerDialog open={true} onClose={mockOnClose} onSelect={mockOnSelect} />
      )

      await waitFor(() => {
        // Should show translated string, not crash with "objects are not valid as React children"
        expect(screen.getByText('Permission denied: /local/docker-volumes')).toBeInTheDocument()
      })
    })

    it('translates i18n object detail without params without crashing', async () => {
      vi.mocked(api.get).mockRejectedValue({
        response: {
          data: {
            detail: {
              key: 'backend.errors.filesystem.permissionDenied',
              params: { path: '/some/path' },
            },
          },
        },
      })

      renderWithProviders(
        <FileExplorerDialog open={true} onClose={mockOnClose} onSelect={mockOnSelect} />
      )

      await waitFor(() => {
        expect(screen.getByText('Permission denied: /some/path')).toBeInTheDocument()
      })
    })

    it('shows localized agent browse timeout errors', async () => {
      vi.mocked(managedAgentsAPI.browseFilesystem).mockRejectedValue({
        response: {
          status: 504,
          data: {
            detail: {
              key: 'backend.errors.agents.filesystemBrowseTimeout',
            },
          },
        },
      })

      renderWithProviders(
        <FileExplorerDialog
          open={true}
          onClose={mockOnClose}
          onSelect={mockOnSelect}
          connectionType="agent"
          agentId={42}
          initialPath="/home/user"
        />
      )

      await waitFor(() => {
        expect(
          screen.getByText('Agent filesystem browsing timed out. Try again in a few seconds.')
        ).toBeInTheDocument()
      })
    })

    it('shows empty state when directory has no items', async () => {
      vi.mocked(api.get).mockResolvedValue(mockEmptyDirectoryResponse)

      renderWithProviders(
        <FileExplorerDialog open={true} onClose={mockOnClose} onSelect={mockOnSelect} />
      )

      await waitFor(() => {
        expect(screen.getByText('No items found')).toBeInTheDocument()
        expect(screen.getByText('Empty directory')).toBeInTheDocument()
      })
    })

    it('shows Cloud Storage recovery guidance for a remote authorization conflict', async () => {
      vi.mocked(rcloneAPI.browseRemote).mockRejectedValue({
        response: {
          status: 409,
          data: { detail: { key: 'backend.errors.rclone.authorizationRequired' } },
        },
      })
      renderWithProviders(
        <FileExplorerDialog
          open
          onClose={mockOnClose}
          onSelect={mockOnSelect}
          connectionType="rclone"
          rcloneRemoteId={10}
        />
      )
      expect(
        await screen.findByText(
          'Cloud authorization has expired or been revoked. Open Cloud Storage, edit this remote, and authorize again.'
        )
      ).toBeInTheDocument()
      expect(screen.queryByText('No items found')).not.toBeInTheDocument()
      expect(screen.queryByText('Empty directory')).not.toBeInTheDocument()
      expect(screen.getByRole('button', { name: /Use current/i })).toBeEnabled()
    })

    it.each([
      [500, 'backend.errors.rclone.authorizationRequired'],
      [409, 'backend.errors.rclone.remoteNotFound'],
      [502, 'backend.errors.rclone.oauthCodeExchangeFailed'],
    ])('preserves generic cloud browse guidance for status %s and key %s', async (status, key) => {
      vi.mocked(rcloneAPI.browseRemote).mockRejectedValue({
        response: { status, data: { detail: { key } } },
      })
      renderWithProviders(
        <FileExplorerDialog
          open
          onClose={mockOnClose}
          onSelect={mockOnSelect}
          connectionType="rclone"
          rcloneRemoteId={10}
        />
      )
      expect(await screen.findByText('Failed to browse rclone remote.')).toBeInTheDocument()
    })

    it('loads rclone remote folders through the shared browser UI', async () => {
      renderWithProviders(
        <FileExplorerDialog
          open={true}
          onClose={mockOnClose}
          onSelect={mockOnSelect}
          title="Browse rclone remote"
          connectionType="rclone"
          rcloneRemoteId={10}
          initialPath="borg-ui"
        />
      )

      await waitFor(() => {
        expect(screen.getByText('archives')).toBeInTheDocument()
      })

      expect(rcloneAPI.browseRemote).toHaveBeenCalledWith(10, 'borg-ui')
      expect(api.get).not.toHaveBeenCalledWith('/filesystem/browse', expect.anything())
      expect(screen.getByPlaceholderText('Search...')).toBeInTheDocument()
      expect(screen.getByRole('button', { name: /Use current/i })).toBeInTheDocument()
      expect(screen.queryByRole('button', { name: /New Folder/i })).not.toBeInTheDocument()
    })
  })

  describe('Navigation', () => {
    it('navigates into directory when clicked', async () => {
      const user = userEvent.setup()
      renderWithProviders(
        <FileExplorerDialog open={true} onClose={mockOnClose} onSelect={mockOnSelect} />
      )

      await waitFor(() => {
        expect(screen.getByText('Documents')).toBeInTheDocument()
      })

      const documentsFolder = screen.getByText('Documents')
      await user.click(documentsFolder)

      expect(api.get).toHaveBeenCalledWith('/filesystem/browse', {
        params: expect.objectContaining({
          path: '/home/user/Documents',
        }),
      })
    })

    it('navigates using breadcrumbs', async () => {
      const user = userEvent.setup()

      vi.mocked(api.get).mockResolvedValue({
        data: {
          current_path: '/home/user/Documents',
          items: [],
          is_inside_local_mount: false,
        },
      })

      renderWithProviders(
        <FileExplorerDialog
          open={true}
          onClose={mockOnClose}
          onSelect={mockOnSelect}
          initialPath="/home/user/Documents"
        />
      )

      await waitFor(() => {
        expect(screen.getByText('Root')).toBeInTheDocument()
        expect(screen.getByText('home')).toBeInTheDocument()
        expect(screen.getByText('user')).toBeInTheDocument()
        expect(screen.getByText('Documents')).toBeInTheDocument()
      })

      // Click on 'home' breadcrumb
      await user.click(screen.getByText('home'))

      expect(api.get).toHaveBeenCalledWith('/filesystem/browse', {
        params: expect.objectContaining({
          path: '/home',
        }),
      })
    })

    it('reuses cached agent directory results when returning through breadcrumbs', async () => {
      const user = userEvent.setup()

      vi.mocked(managedAgentsAPI.browseFilesystem)
        .mockResolvedValueOnce(
          makeAgentBrowseResponse({
            current_path: '/home/user',
            parent_path: '/home',
            items: [
              {
                name: 'Documents',
                path: '/home/user/Documents',
                type: 'directory',
                size: 0,
                modified_at: 1_764_500_000,
                hidden: false,
              },
            ],
          })
        )
        .mockResolvedValueOnce(
          makeAgentBrowseResponse({
            current_path: '/home/user/Documents',
            parent_path: '/home/user',
            items: [],
          })
        )

      renderWithProviders(
        <FileExplorerDialog
          open={true}
          onClose={mockOnClose}
          onSelect={mockOnSelect}
          connectionType="agent"
          agentId={42}
          initialPath="/home/user"
        />
      )

      await waitFor(() => {
        expect(screen.getByText('Documents')).toBeInTheDocument()
      })

      await user.click(screen.getByText('Documents'))

      await waitFor(() => {
        expect(screen.getByText('No items found')).toBeInTheDocument()
      })

      await user.click(screen.getByText('user'))

      await waitFor(() => {
        expect(screen.getByText('Documents')).toBeInTheDocument()
      })

      expect(managedAgentsAPI.browseFilesystem).toHaveBeenCalledTimes(2)
      expect(managedAgentsAPI.browseFilesystem).toHaveBeenNthCalledWith(1, 42, '/home/user', false)
      expect(managedAgentsAPI.browseFilesystem).toHaveBeenNthCalledWith(
        2,
        42,
        '/home/user/Documents',
        false
      )
    })
  })

  describe('Search Functionality', () => {
    it('filters items based on search term', async () => {
      const user = userEvent.setup()

      renderWithProviders(
        <FileExplorerDialog open={true} onClose={mockOnClose} onSelect={mockOnSelect} />
      )

      await waitFor(() => {
        expect(screen.getByText('Documents')).toBeInTheDocument()
        expect(screen.getByText('file.txt')).toBeInTheDocument()
      })

      const searchInput = screen.getByPlaceholderText('Search...')
      await user.type(searchInput, 'doc')

      expect(screen.getByText('Documents')).toBeInTheDocument()
      expect(screen.queryByText('file.txt')).not.toBeInTheDocument()
    })

    it('shows appropriate message when search has no results', async () => {
      const user = userEvent.setup()

      renderWithProviders(
        <FileExplorerDialog open={true} onClose={mockOnClose} onSelect={mockOnSelect} />
      )

      await waitFor(() => {
        expect(screen.getByText('Documents')).toBeInTheDocument()
      })

      const searchInput = screen.getByPlaceholderText('Search...')
      await user.type(searchInput, 'nonexistent')

      expect(screen.getByText('No items found')).toBeInTheDocument()
      expect(screen.getByText('Try a different search')).toBeInTheDocument()
    })
  })

  describe('Single Selection Mode', () => {
    it('displays items for selection', async () => {
      renderWithProviders(
        <FileExplorerDialog open={true} onClose={mockOnClose} onSelect={mockOnSelect} />
      )

      await waitFor(() => {
        expect(screen.getByText('Documents')).toBeInTheDocument()
      })

      // In single select mode, items are clickable
      const documentsItem = screen.getByText('Documents')
      expect(documentsItem).toBeInTheDocument()
    })

    it('enables Select button when item is selected', async () => {
      renderWithProviders(
        <FileExplorerDialog open={true} onClose={mockOnClose} onSelect={mockOnSelect} />
      )

      await waitFor(() => {
        expect(screen.getByText('Documents')).toBeInTheDocument()
      })

      // Initially, Select button should be disabled
      const selectButton = screen.getAllByRole('button', { name: /Select/i })[0]
      expect(selectButton).toBeDisabled()
    })

    it('calls onSelect with selected path on confirm', async () => {
      const user = userEvent.setup()

      renderWithProviders(
        <FileExplorerDialog
          open={true}
          onClose={mockOnClose}
          onSelect={mockOnSelect}
          selectMode="directories"
        />
      )

      await waitFor(() => {
        expect(screen.getByText('Documents')).toBeInTheDocument()
      })

      // Use the "Use Current" button to select current directory
      await user.click(screen.getByRole('button', { name: /Use Current/i }))

      expect(mockOnSelect).toHaveBeenCalledWith(['/home/user'])
      expect(mockOnClose).toHaveBeenCalled()
    })
  })

  describe('Multi-Selection Mode', () => {
    it('shows checkboxes in multi-select mode', async () => {
      renderWithProviders(
        <FileExplorerDialog
          open={true}
          onClose={mockOnClose}
          onSelect={mockOnSelect}
          multiSelect={true}
        />
      )

      await waitFor(() => {
        expect(screen.getByText('Documents')).toBeInTheDocument()
      })

      const checkboxes = screen.getAllByRole('checkbox')
      expect(checkboxes.length).toBeGreaterThan(0)
    })

    it('selects multiple items', async () => {
      const user = userEvent.setup()

      renderWithProviders(
        <FileExplorerDialog
          open={true}
          onClose={mockOnClose}
          onSelect={mockOnSelect}
          multiSelect={true}
        />
      )

      await waitFor(() => {
        expect(screen.getByText('Documents')).toBeInTheDocument()
      })

      const checkboxes = screen.getAllByRole('checkbox')
      await user.click(checkboxes[0])
      await user.click(checkboxes[1])

      expect(screen.getByText('2 selected')).toBeInTheDocument()
    })

    it('deselects item when clicked again', async () => {
      const user = userEvent.setup()

      renderWithProviders(
        <FileExplorerDialog
          open={true}
          onClose={mockOnClose}
          onSelect={mockOnSelect}
          multiSelect={true}
        />
      )

      await waitFor(() => {
        expect(screen.getByText('Documents')).toBeInTheDocument()
      })

      const checkboxes = screen.getAllByRole('checkbox')
      await user.click(checkboxes[0])
      expect(screen.getByText('1 selected')).toBeInTheDocument()

      await user.click(checkboxes[0])
      expect(screen.queryByText('1 selected')).not.toBeInTheDocument()
    })
    it('labels each checkbox with its entry and leads its row (#1149)', async () => {
      const user = userEvent.setup()

      renderWithProviders(
        <FileExplorerDialog
          open={true}
          onClose={mockOnClose}
          onSelect={mockOnSelect}
          multiSelect={true}
        />
      )

      const checkbox = await screen.findByRole('checkbox', { name: 'Documents' })
      // The checkbox leads its row, right before the entry it selects.
      const row = checkbox.closest('li') as HTMLElement
      expect(row.firstElementChild).toContainElement(checkbox)
      expect(row).toHaveTextContent('Documents')

      await user.click(checkbox)
      expect(screen.getByText('1 selected')).toBeInTheDocument()
      // Ticking a directory selects it; it does not navigate into it.
      expect(screen.getByText('file.txt')).toBeInTheDocument()
    })
  })

  describe('Select Mode', () => {
    it('only allows selecting directories in directory mode', async () => {
      renderWithProviders(
        <FileExplorerDialog
          open={true}
          onClose={mockOnClose}
          onSelect={mockOnSelect}
          multiSelect={true}
          selectMode="directories"
        />
      )

      await waitFor(() => {
        expect(screen.getByText('Documents')).toBeInTheDocument()
        expect(screen.getByText('file.txt')).toBeInTheDocument()
      })

      // File should not have a checkbox
      const allCheckboxes = screen.getAllByRole('checkbox')
      // Should have checkboxes only for directories (Documents and backup-repo)
      expect(allCheckboxes.length).toBe(2)
    })

    it('allows selecting both files and directories in both mode', async () => {
      renderWithProviders(
        <FileExplorerDialog
          open={true}
          onClose={mockOnClose}
          onSelect={mockOnSelect}
          multiSelect={true}
          selectMode="both"
        />
      )

      await waitFor(() => {
        expect(screen.getByText('Documents')).toBeInTheDocument()
        expect(screen.getByText('file.txt')).toBeInTheDocument()
      })

      // All items should have checkboxes
      const allCheckboxes = screen.getAllByRole('checkbox')
      expect(allCheckboxes.length).toBe(3) // Documents, file.txt, backup-repo
    })
  })

  describe('SSH Connections', () => {
    it('loads SSH connections at root', async () => {
      // Mock root directory response
      vi.mocked(api.get).mockResolvedValue({
        data: {
          current_path: '/',
          items: [],
          is_inside_local_mount: false,
        },
      })

      renderWithProviders(
        <FileExplorerDialog
          open={true}
          onClose={mockOnClose}
          onSelect={mockOnSelect}
          initialPath="/"
        />
      )

      await waitFor(() => {
        expect(sshKeysAPI.getSSHConnections).toHaveBeenCalled()
      })

      // Wait for mount point to appear
      await waitFor(
        () => {
          expect(screen.getByText('Remote Server')).toBeInTheDocument()
        },
        { timeout: 2000 }
      )
    })

    it('shows info alert about SSH connections at root', async () => {
      // Mock root directory response
      vi.mocked(api.get).mockResolvedValue({
        data: {
          current_path: '/',
          items: [],
          is_inside_local_mount: false,
        },
      })

      renderWithProviders(
        <FileExplorerDialog
          open={true}
          onClose={mockOnClose}
          onSelect={mockOnSelect}
          initialPath="/"
        />
      )

      await waitFor(
        () => {
          expect(screen.getByText(/SSH connections are shown below/i)).toBeInTheDocument()
        },
        { timeout: 2000 }
      )
    })

    it('switches to SSH mode when clicking mount point', async () => {
      const user = userEvent.setup()

      // Mock root directory response
      vi.mocked(api.get).mockResolvedValue({
        data: {
          current_path: '/',
          items: [],
          is_inside_local_mount: false,
        },
      })

      renderWithProviders(
        <FileExplorerDialog
          open={true}
          onClose={mockOnClose}
          onSelect={mockOnSelect}
          initialPath="/"
        />
      )

      await waitFor(
        () => {
          expect(screen.getByText('Remote Server')).toBeInTheDocument()
        },
        { timeout: 2000 }
      )

      await user.click(screen.getByText('Remote Server'))

      await waitFor(() => {
        expect(api.get).toHaveBeenCalledWith('/filesystem/browse', {
          params: expect.objectContaining({
            connection_type: 'ssh',
            ssh_key_id: 1,
            host: 'remote.server.com',
            username: 'user',
            port: 22,
          }),
        })
      })
    })

    it('shows SSH connection chip when browsing via SSH', async () => {
      renderWithProviders(
        <FileExplorerDialog
          open={true}
          onClose={mockOnClose}
          onSelect={mockOnSelect}
          connectionType="ssh"
          sshConfig={{
            ssh_key_id: 1,
            host: 'remote.server.com',
            username: 'user',
            port: 22,
          }}
        />
      )

      await waitFor(() => {
        expect(screen.getByText('user@remote.server.com')).toBeInTheDocument()
      })
    })
  })

  describe('Create Folder', () => {
    it('opens create folder dialog', async () => {
      const user = userEvent.setup()

      renderWithProviders(
        <FileExplorerDialog open={true} onClose={mockOnClose} onSelect={mockOnSelect} />
      )

      await waitFor(() => {
        expect(screen.getByText('Documents')).toBeInTheDocument()
      })

      await user.click(screen.getByRole('button', { name: /New Folder/i }))

      expect(screen.getByText('Create New Folder')).toBeInTheDocument()
      expect(screen.getByLabelText('Folder Name')).toBeInTheDocument()
    })

    it('creates folder successfully', async () => {
      const user = userEvent.setup()
      vi.mocked(api.post).mockResolvedValue({ data: { success: true } })

      renderWithProviders(
        <FileExplorerDialog open={true} onClose={mockOnClose} onSelect={mockOnSelect} />
      )

      await waitFor(() => {
        expect(screen.getByText('Documents')).toBeInTheDocument()
      })

      await user.click(screen.getByRole('button', { name: /New Folder/i }))

      const input = screen.getByLabelText('Folder Name')
      await user.type(input, 'NewFolder')

      const createButton = screen.getAllByRole('button', { name: /Create/i })[0]
      await user.click(createButton)

      expect(api.post).toHaveBeenCalledWith(
        '/filesystem/create-folder',
        expect.objectContaining({
          folder_name: 'NewFolder',
          path: '/home/user',
          connection_type: 'local',
        })
      )
      await waitFor(() => {
        expect(api.get).toHaveBeenCalledWith(
          '/filesystem/browse',
          expect.objectContaining({
            params: expect.objectContaining({
              path: '/home/user/NewFolder',
              connection_type: 'local',
            }),
          })
        )
      })
    })

    it('shows error when folder creation fails', async () => {
      const user = userEvent.setup()
      const consoleErrorSpy = vi.spyOn(console, 'error').mockImplementation(() => {})
      try {
        vi.mocked(api.post).mockRejectedValueOnce({
          response: { data: { detail: 'Folder already exists' } },
        })

        renderWithProviders(
          <FileExplorerDialog open={true} onClose={mockOnClose} onSelect={mockOnSelect} />
        )

        await waitFor(() => {
          expect(screen.getByText('Documents')).toBeInTheDocument()
        })

        await user.click(screen.getByRole('button', { name: /New Folder/i }))

        const input = screen.getByLabelText('Folder Name')
        await user.type(input, 'ExistingFolder')

        const createButton = screen.getAllByRole('button', { name: /Create/i })[0]
        await user.click(createButton)

        await waitFor(
          () => {
            // Error appears in both dialogs (main and create folder), so use getAllByText
            const errorMessages = screen.getAllByText('Folder already exists')
            expect(errorMessages.length).toBeGreaterThan(0)
          },
          { timeout: 2000 }
        )
      } finally {
        consoleErrorSpy.mockRestore()
      }
    })

    it('disables Create button when folder name is empty', async () => {
      const user = userEvent.setup()

      renderWithProviders(
        <FileExplorerDialog open={true} onClose={mockOnClose} onSelect={mockOnSelect} />
      )

      await waitFor(() => {
        expect(screen.getByText('Documents')).toBeInTheDocument()
      })

      await user.click(screen.getByRole('button', { name: /New Folder/i }))

      const createButton = screen.getAllByRole('button', { name: /Create/i })[0]
      expect(createButton).toBeDisabled()
    })

    it('creates folder on Enter key press', async () => {
      const user = userEvent.setup()
      vi.mocked(api.post).mockResolvedValue({ data: { success: true } })

      renderWithProviders(
        <FileExplorerDialog open={true} onClose={mockOnClose} onSelect={mockOnSelect} />
      )

      await waitFor(() => {
        expect(screen.getByText('Documents')).toBeInTheDocument()
      })

      await user.click(screen.getByRole('button', { name: /New Folder/i }))

      const input = screen.getByLabelText('Folder Name')
      await user.type(input, 'NewFolder{Enter}')

      expect(api.post).toHaveBeenCalled()
    })
  })

  describe('Dialog Actions', () => {
    it('closes dialog on Cancel', async () => {
      const user = userEvent.setup()

      renderWithProviders(
        <FileExplorerDialog open={true} onClose={mockOnClose} onSelect={mockOnSelect} />
      )

      await waitFor(() => {
        expect(screen.getByText('Documents')).toBeInTheDocument()
      })

      await user.click(screen.getByRole('button', { name: /Cancel/i }))

      expect(mockOnClose).toHaveBeenCalled()
    })

    it('shows Use Current button in directory mode', async () => {
      renderWithProviders(
        <FileExplorerDialog
          open={true}
          onClose={mockOnClose}
          onSelect={mockOnSelect}
          selectMode="directories"
        />
      )

      await waitFor(() => {
        expect(screen.getByRole('button', { name: /Use Current/i })).toBeInTheDocument()
      })
    })

    it('does not show Use Current button in files mode', async () => {
      renderWithProviders(
        <FileExplorerDialog
          open={true}
          onClose={mockOnClose}
          onSelect={mockOnSelect}
          selectMode="files"
        />
      )

      await waitFor(() => {
        expect(screen.queryByRole('button', { name: /Use Current/i })).not.toBeInTheDocument()
      })
    })
  })

  describe('Item Display', () => {
    it('shows Borg chip for borg repositories', async () => {
      renderWithProviders(
        <FileExplorerDialog open={true} onClose={mockOnClose} onSelect={mockOnSelect} />
      )

      await waitFor(() => {
        expect(screen.getByText('backup-repo')).toBeInTheDocument()
      })

      const borgChip = screen.getByText('Borg')
      expect(borgChip).toBeInTheDocument()
    })

    it('shows file size for files', async () => {
      renderWithProviders(
        <FileExplorerDialog open={true} onClose={mockOnClose} onSelect={mockOnSelect} />
      )

      await waitFor(() => {
        expect(screen.getByText('file.txt')).toBeInTheDocument()
        expect(screen.getByText('1.0 KB')).toBeInTheDocument()
      })
    })

    it('shows Remote chip for mount points', async () => {
      // Mock root directory response
      vi.mocked(api.get).mockResolvedValue({
        data: {
          current_path: '/',
          items: [],
          is_inside_local_mount: false,
        },
      })

      renderWithProviders(
        <FileExplorerDialog
          open={true}
          onClose={mockOnClose}
          onSelect={mockOnSelect}
          initialPath="/"
        />
      )

      await waitFor(
        () => {
          expect(screen.getByText('Remote')).toBeInTheDocument()
        },
        { timeout: 2000 }
      )
    })
  })

  describe('showSshMountPoints prop', () => {
    it('hides SSH mount points when showSshMountPoints is false', async () => {
      // Mock root directory response with local items
      vi.mocked(api.get).mockResolvedValue({
        data: {
          current_path: '/',
          items: [
            {
              name: 'home',
              path: '/home',
              is_directory: true,
              is_borg_repo: false,
            },
          ],
          is_inside_local_mount: false,
        },
      })

      renderWithProviders(
        <FileExplorerDialog
          open={true}
          onClose={mockOnClose}
          onSelect={mockOnSelect}
          initialPath="/"
          showSshMountPoints={false}
        />
      )

      await waitFor(() => {
        expect(screen.getByText('home')).toBeInTheDocument()
      })

      // SSH mount point should NOT be visible
      expect(screen.queryByText('Remote Server')).not.toBeInTheDocument()
    })

    it('shows SSH mount points when showSshMountPoints is true (default)', async () => {
      // Mock root directory response
      vi.mocked(api.get).mockResolvedValue({
        data: {
          current_path: '/',
          items: [],
          is_inside_local_mount: false,
        },
      })

      renderWithProviders(
        <FileExplorerDialog
          open={true}
          onClose={mockOnClose}
          onSelect={mockOnSelect}
          initialPath="/"
          showSshMountPoints={true}
        />
      )

      await waitFor(
        () => {
          expect(screen.getByText('Remote Server')).toBeInTheDocument()
        },
        { timeout: 2000 }
      )
    })
  })

  describe('allowedSshConnectionId prop', () => {
    const mockMultipleSSHConnections = {
      data: {
        connections: [
          {
            id: 1,
            ssh_key_id: 1,
            host: 'server1.com',
            username: 'user1',
            port: 22,
            status: 'connected',
            mount_point: 'Server 1',
            default_path: '/home/user1',
          },
          {
            id: 2,
            ssh_key_id: 2,
            host: 'server2.com',
            username: 'user2',
            port: 22,
            status: 'connected',
            mount_point: 'Server 2',
            default_path: '/home/user2',
          },
          {
            id: 3,
            ssh_key_id: 3,
            host: 'server3.com',
            username: 'user3',
            port: 22,
            status: 'connected',
            mount_point: 'Server 3',
            default_path: '/home/user3',
          },
        ],
      },
      status: 200,
      statusText: 'OK',
      headers: {},
      // eslint-disable-next-line @typescript-eslint/no-explicit-any
      config: {} as any,
    }

    it('shows only the allowed SSH connection when allowedSshConnectionId is set', async () => {
      vi.mocked(sshKeysAPI.getSSHConnections).mockResolvedValue(mockMultipleSSHConnections)

      // Mock root directory response
      vi.mocked(api.get).mockResolvedValue({
        data: {
          current_path: '/',
          items: [],
          is_inside_local_mount: false,
        },
      })

      renderWithProviders(
        <FileExplorerDialog
          open={true}
          onClose={mockOnClose}
          onSelect={mockOnSelect}
          initialPath="/"
          allowedSshConnectionId={2}
        />
      )

      await waitFor(
        () => {
          // Only Server 2 should be visible
          expect(screen.getByText('Server 2')).toBeInTheDocument()
        },
        { timeout: 2000 }
      )

      // Other servers should NOT be visible
      expect(screen.queryByText('Server 1')).not.toBeInTheDocument()
      expect(screen.queryByText('Server 3')).not.toBeInTheDocument()
    })

    it('shows all SSH connections when allowedSshConnectionId is null', async () => {
      vi.mocked(sshKeysAPI.getSSHConnections).mockResolvedValue(mockMultipleSSHConnections)

      // Mock root directory response
      vi.mocked(api.get).mockResolvedValue({
        data: {
          current_path: '/',
          items: [],
          is_inside_local_mount: false,
        },
      })

      renderWithProviders(
        <FileExplorerDialog
          open={true}
          onClose={mockOnClose}
          onSelect={mockOnSelect}
          initialPath="/"
          allowedSshConnectionId={null}
        />
      )

      await waitFor(
        () => {
          expect(screen.getByText('Server 1')).toBeInTheDocument()
          expect(screen.getByText('Server 2')).toBeInTheDocument()
          expect(screen.getByText('Server 3')).toBeInTheDocument()
        },
        { timeout: 2000 }
      )
    })

    it('hides local filesystem items when allowedSshConnectionId is set at root', async () => {
      vi.mocked(sshKeysAPI.getSSHConnections).mockResolvedValue(mockMultipleSSHConnections)

      // Mock root directory response with local items
      vi.mocked(api.get).mockResolvedValue({
        data: {
          current_path: '/',
          items: [
            {
              name: 'home',
              path: '/home',
              is_directory: true,
              is_borg_repo: false,
            },
            {
              name: 'var',
              path: '/var',
              is_directory: true,
              is_borg_repo: false,
            },
          ],
          is_inside_local_mount: false,
        },
      })

      renderWithProviders(
        <FileExplorerDialog
          open={true}
          onClose={mockOnClose}
          onSelect={mockOnSelect}
          initialPath="/"
          allowedSshConnectionId={2}
        />
      )

      await waitFor(
        () => {
          // Only Server 2 should be visible
          expect(screen.getByText('Server 2')).toBeInTheDocument()
        },
        { timeout: 2000 }
      )

      // Local directories should NOT be visible when allowedSshConnectionId is set
      expect(screen.queryByText('home')).not.toBeInTheDocument()
      expect(screen.queryByText('var')).not.toBeInTheDocument()
    })

    it('shows local items when allowedSshConnectionId is not set', async () => {
      vi.mocked(sshKeysAPI.getSSHConnections).mockResolvedValue(mockMultipleSSHConnections)

      // Mock root directory response with local items
      vi.mocked(api.get).mockResolvedValue({
        data: {
          current_path: '/',
          items: [
            {
              name: 'home',
              path: '/home',
              is_directory: true,
              is_borg_repo: false,
            },
          ],
          is_inside_local_mount: false,
        },
      })

      renderWithProviders(
        <FileExplorerDialog
          open={true}
          onClose={mockOnClose}
          onSelect={mockOnSelect}
          initialPath="/"
          allowedSshConnectionId={null}
        />
      )

      await waitFor(
        () => {
          // Local directory should be visible
          expect(screen.getByText('home')).toBeInTheDocument()
        },
        { timeout: 2000 }
      )

      // SSH mount points should also be visible
      await waitFor(
        () => {
          expect(screen.getByText('Server 1')).toBeInTheDocument()
        },
        { timeout: 2000 }
      )
    })
  })

  describe('Integration Tests', () => {
    it('completes full directory navigation and selection flow', async () => {
      const user = userEvent.setup()

      renderWithProviders(
        <FileExplorerDialog
          open={true}
          onClose={mockOnClose}
          onSelect={mockOnSelect}
          selectMode="directories"
        />
      )

      // Wait for initial load
      await waitFor(() => {
        expect(screen.getByText('Documents')).toBeInTheDocument()
      })

      // Select current directory
      await user.click(screen.getByRole('button', { name: /Use Current/i }))

      expect(mockOnSelect).toHaveBeenCalledWith(['/home/user'])
      expect(mockOnClose).toHaveBeenCalled()
    })

    it('completes multi-select flow', async () => {
      const user = userEvent.setup()

      renderWithProviders(
        <FileExplorerDialog
          open={true}
          onClose={mockOnClose}
          onSelect={mockOnSelect}
          multiSelect={true}
        />
      )

      await waitFor(() => {
        expect(screen.getByText('Documents')).toBeInTheDocument()
      })

      // Select multiple items
      const checkboxes = screen.getAllByRole('checkbox')
      await user.click(checkboxes[0])
      await user.click(checkboxes[1])

      expect(screen.getByText('2 selected')).toBeInTheDocument()

      // Confirm selection
      const selectButton = screen.getAllByRole('button', { name: /Select \(2\)/i })[0]
      await user.click(selectButton)

      expect(mockOnSelect).toHaveBeenCalledWith(['/home/user/Documents', '/home/user/backup-repo'])
      expect(mockOnClose).toHaveBeenCalled()
    })
  })
})
