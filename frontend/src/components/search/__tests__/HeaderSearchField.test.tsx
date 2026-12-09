import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent } from '@testing-library/react'
import { renderWithProviders, screen, userEvent, waitFor } from '../../../test/test-utils'
import HeaderSearchField from '../HeaderSearchField'

const tabs = vi.hoisted(() => ({ archives: true }))
vi.mock('../../../context/AppContext', async (importOriginal) => ({
  ...((await importOriginal()) as object),
  useTabEnablement: () => ({ tabEnablement: { archives: tabs.archives } }),
}))

const mobile = vi.hoisted(() => ({ value: false }))
vi.mock('@mui/material', async (importOriginal) => ({
  ...((await importOriginal()) as object),
  useMediaQuery: () => mobile.value,
}))

describe('HeaderSearchField', () => {
  beforeEach(() => {
    tabs.archives = true
    mobile.value = false
  })

  it('opens the search page for the term on Enter', async () => {
    const user = userEvent.setup()
    renderWithProviders(<HeaderSearchField />, { initialRoute: '/dashboard' })

    await user.type(
      screen.getByRole('textbox', { name: 'Search all backups' }),
      'tax return{Enter}'
    )

    await waitFor(() => {
      expect(window.location.pathname).toBe('/search')
      expect(new URLSearchParams(window.location.search).get('q')).toBe('tax return')
    })
  })

  it('ignores a blank term', async () => {
    const user = userEvent.setup()
    renderWithProviders(<HeaderSearchField />, { initialRoute: '/dashboard' })

    await user.type(screen.getByRole('textbox', { name: 'Search all backups' }), '   {Enter}')

    expect(window.location.pathname).toBe('/dashboard')
  })

  it.each([{ metaKey: true }, { ctrlKey: true }])('focuses on K with %o', (modifier) => {
    renderWithProviders(<HeaderSearchField />)

    fireEvent.keyDown(window, { key: 'k', ...modifier })

    expect(screen.getByRole('textbox', { name: 'Search all backups' })).toHaveFocus()
  })

  it('collapses to a button on small screens that opens the field', async () => {
    mobile.value = true
    const user = userEvent.setup()
    renderWithProviders(<HeaderSearchField />)

    expect(screen.queryByRole('textbox', { name: 'Search all backups' })).not.toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: 'Search all backups' }))

    expect(screen.getByRole('textbox', { name: 'Search all backups' })).toHaveFocus()
  })

  it('keeps a field in use open when the screen narrows', async () => {
    const user = userEvent.setup()
    const { rerender } = renderWithProviders(<HeaderSearchField />)
    await user.type(screen.getByRole('textbox', { name: 'Search all backups' }), 'tax')

    mobile.value = true
    rerender(<HeaderSearchField />)

    const box = screen.getByRole('textbox', { name: 'Search all backups' })
    expect(box).toHaveValue('tax')
    expect(box).toHaveFocus()
  })

  it('closes the opened field on Escape', async () => {
    mobile.value = true
    const user = userEvent.setup()
    renderWithProviders(<HeaderSearchField />)
    await user.click(screen.getByRole('button', { name: 'Search all backups' }))

    await user.keyboard('{Escape}')

    expect(screen.queryByRole('textbox', { name: 'Search all backups' })).not.toBeInTheDocument()
  })

  it('offers touch users a close button that clears the opened field', async () => {
    mobile.value = true
    const user = userEvent.setup()
    renderWithProviders(<HeaderSearchField />)
    await user.click(screen.getByRole('button', { name: 'Search all backups' }))
    await user.type(screen.getByRole('textbox', { name: 'Search all backups' }), 'tax')

    await user.click(screen.getByRole('button', { name: 'Close search' }))

    expect(screen.queryByRole('textbox', { name: 'Search all backups' })).not.toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: 'Search all backups' }))
    expect(screen.getByRole('textbox', { name: 'Search all backups' })).toHaveValue('')
  })

  it('is hidden without access to archives', () => {
    tabs.archives = false
    renderWithProviders(<HeaderSearchField />)

    expect(screen.queryByRole('textbox')).not.toBeInTheDocument()
  })
})
