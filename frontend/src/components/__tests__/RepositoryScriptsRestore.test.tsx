import { screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, describe, expect, it, vi, type Mock } from 'vitest'
import { renderWithProviders } from '../../test/test-utils'
import api from '../../services/api'
import RepositoryScriptsSection from '../RepositoryScriptsSection'

vi.mock('../../services/api', () => ({
  default: { get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn() },
}))

const hook = (id: number, name: string, extra = {}) => ({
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
  ...extra,
})

const renderSection = (props = {}) =>
  renderWithProviders(
    <RepositoryScriptsSection
      repositoryId={7}
      preBackupScript=""
      postBackupScript=""
      onPreBackupScriptChange={vi.fn()}
      onPostBackupScriptChange={vi.fn()}
      onOpenPreScriptDialog={vi.fn()}
      onOpenPostScriptDialog={vi.fn()}
      {...props}
    />
  )

describe('RepositoryScriptsSection', () => {
  afterEach(() => vi.unstubAllGlobals())

  beforeEach(() => {
    vi.clearAllMocks()
    ;(api.get as Mock).mockImplementation((url: string) =>
      Promise.resolve({
        data:
          url === '/repositories/7/scripts'
            ? {
                pre_backup: [hook(3, 'dump-db', { continue_on_error: true })],
                post_backup: [hook(4, 'notify', { custom_run_on: 'success' })],
                pre_restore: [hook(1, 'stop-app', { continue_on_error: true })],
                post_restore: [hook(2, 'start-app')],
              }
            : [],
      })
    )
  })

  it('shows backup lanes first and restore lanes behind the switch (#1518)', async () => {
    const user = userEvent.setup()
    renderSection()

    const backup = await screen.findByRole('button', { name: /Backup/ })
    const restore = screen.getByRole('button', { name: /Restore/ })
    // every hook is counted, the hidden side included
    await waitFor(() => expect(within(backup).getByText('2')).toBeInTheDocument())
    expect(within(restore).getByText('2')).toBeInTheDocument()
    expect(screen.getByRole('region', { name: 'Pre-Backup Scripts' })).toBeVisible()
    expect(screen.queryByRole('region', { name: 'Pre-Restore Scripts' })).not.toBeInTheDocument()

    await user.click(restore)

    const preRestore = screen.getByRole('region', { name: 'Pre-Restore Scripts' })
    expect(within(preRestore).getByText('stop-app')).toBeInTheDocument()
    // a pre-restore hook can continue on error too
    expect(within(preRestore).getByText('#1 · 300s · continues on error')).toBeInTheDocument()
    expect(
      within(screen.getByRole('region', { name: 'Post-Restore Scripts' })).getByText('start-app')
    ).toBeInTheDocument()
    // restore hooks take no inline script: Add goes straight to the library
    await user.click(within(preRestore).getByRole('button', { name: 'Add' }))
    expect(await screen.findByRole('dialog')).toBeInTheDocument()
    expect(screen.queryByRole('menuitem', { name: 'Write inline script' })).not.toBeInTheDocument()
  })

  it('sums each script up in one caption line', async () => {
    renderSection()

    const pre = screen.getByRole('region', { name: 'Pre-Backup Scripts' })
    expect(await within(pre).findByText('#1 · 300s · continues on error')).toBeInTheDocument()
    expect(await screen.findByText('#1 · 300s · after success')).toBeInTheDocument()
  })

  it('moves parameters and removal into the row menu', async () => {
    const user = userEvent.setup()
    ;(api.delete as Mock).mockResolvedValue({ data: {} })
    vi.stubGlobal(
      'confirm',
      vi.fn(() => true)
    )
    renderSection()

    await user.click(await screen.findByRole('button', { name: 'More actions for dump-db' }))
    await user.click(screen.getByRole('menuitem', { name: 'Remove' }))

    await waitFor(() => expect(api.delete).toHaveBeenCalledWith('/repositories/7/scripts/3'))
  })
})

describe('RepositoryScriptsSection add menu', () => {
  it('offers the library and an inline script for an empty backup hook', async () => {
    const user = userEvent.setup()
    vi.clearAllMocks()
    ;(api.get as Mock).mockResolvedValue({ data: [] })
    const onOpenPre = vi.fn()
    renderSection({ onOpenPreScriptDialog: onOpenPre })

    const pre = screen.getByRole('region', { name: 'Pre-Backup Scripts' })
    await user.click(within(pre).getByRole('button', { name: 'Add' }))
    expect(await screen.findByRole('menuitem', { name: 'From script library' })).toBeInTheDocument()
    await user.click(screen.getByRole('menuitem', { name: 'Write inline script' }))

    expect(onOpenPre).toHaveBeenCalled()
  })
})

describe('RepositoryScriptsSection for a repository not created yet', () => {
  beforeEach(() => {
    vi.clearAllMocks()
  })

  it('offers only inline scripts and says when library scripts arrive', async () => {
    const user = userEvent.setup()
    const onOpenPre = vi.fn()
    const onPreChange = vi.fn()
    renderSection({
      repositoryId: null,
      preBackupScript: 'echo hi',
      preHookTimeout: 60,
      onOpenPreScriptDialog: onOpenPre,
      onPreBackupScriptChange: onPreChange,
    })

    expect(api.get).not.toHaveBeenCalled()
    const pre = screen.getByRole('region', { name: 'Pre-Backup Scripts' })
    expect(within(pre).getByText('Inline Script')).toBeInTheDocument()
    expect(within(pre).getByText('60s')).toBeInTheDocument()
    // one inline script per hook: written already, so nothing more to add
    expect(within(pre).queryByRole('button', { name: 'Add' })).not.toBeInTheDocument()
    expect(
      within(pre).getByText('Create the repository first to add library scripts')
    ).toBeInTheDocument()

    await user.click(within(pre).getByRole('button', { name: 'Edit inline script' }))
    expect(onOpenPre).toHaveBeenCalled()

    // the empty lane's single action is a plain button, no menu
    const post = screen.getByRole('region', { name: 'Post-Backup Scripts' })
    expect(within(post).getByText('No scripts yet')).toBeInTheDocument()
    expect(within(post).getByRole('button', { name: 'Add' })).not.toHaveAttribute('aria-haspopup')

    await user.click(within(pre).getByRole('button', { name: 'More actions for Inline Script' }))
    await user.click(screen.getByRole('menuitem', { name: 'Remove' }))
    expect(onPreChange).toHaveBeenCalledWith('')
  })
})
