import { describe, expect, it } from 'vitest'
import { screen } from '@testing-library/react'
import { renderWithProviders } from '../../../test/test-utils'
import { SystemChip } from '../SystemChip'

describe('SystemChip', () => {
  it('marks a system plan or repository', () => {
    renderWithProviders(<SystemChip systemRole="this_machine" />)
    expect(screen.getByText('System')).toBeInTheDocument()
  })

  it('renders nothing for ordinary ones', () => {
    renderWithProviders(<SystemChip systemRole={null} />)
    expect(screen.queryByText('System')).not.toBeInTheDocument()
  })
})
