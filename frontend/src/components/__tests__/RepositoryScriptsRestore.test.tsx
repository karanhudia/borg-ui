import { screen } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi, type Mock } from 'vitest'
import { renderWithProviders } from '../../test/test-utils'
import api from '../../services/api'
import RepositoryScriptsSection from '../RepositoryScriptsSection'

vi.mock('../../services/api', () => ({
  default: { get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn() },
}))

const hook = (id: number, name: string) => ({
  id,
  script_id: id,
  agent_script_name: null,
  is_agent_script: false,
  script_name: name,
  script_description: null,
  execution_order: 1,
  enabled: true,
  custom_timeout: null,
  custom_run_on: null,
  continue_on_error: false,
  skip_on_failure: false,
  default_timeout: 300,
  default_run_on: 'always',
  parameters: [],
  parameter_values: null,
})

describe('RepositoryScriptsSection restore hooks (#1518)', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    ;(api.get as Mock).mockImplementation((url: string) =>
      Promise.resolve({
        data:
          url === '/repositories/7/scripts'
            ? {
                pre_backup: [],
                post_backup: [],
                pre_restore: [hook(1, 'stop-app')],
                post_restore: [hook(2, 'start-app')],
              }
            : [],
      })
    )
  })

  it('lists the pre-restore and post-restore scripts under their own headings', async () => {
    renderWithProviders(
      <RepositoryScriptsSection
        repositoryId={7}
        preBackupScript=""
        postBackupScript=""
        onPreBackupScriptChange={vi.fn()}
        onPostBackupScriptChange={vi.fn()}
        onOpenPreScriptDialog={vi.fn()}
        onOpenPostScriptDialog={vi.fn()}
      />
    )

    expect(screen.getByText('Pre-Restore Scripts')).toBeInTheDocument()
    expect(screen.getByText('Post-Restore Scripts')).toBeInTheDocument()
    expect(await screen.findByText('stop-app')).toBeInTheDocument()
    expect(await screen.findByText('start-app')).toBeInTheDocument()
  })
})
