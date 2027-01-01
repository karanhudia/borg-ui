import type { Meta, StoryObj } from '@storybook/react-vite'
import { Button, DialogActions, DialogContent, DialogContentText, DialogTitle } from '@mui/material'
import ResponsiveDialog from './ResponsiveDialog'

const meta: Meta<typeof ResponsiveDialog> = {
  title: 'Shared/ResponsiveDialog',
  component: ResponsiveDialog,
  parameters: { layout: 'fullscreen' },
  args: {
    open: true,
    onClose: () => {},
    maxWidth: 'sm',
    fullWidth: true,
    'aria-describedby': 'responsive-dialog-story-description',
    children: (
      <>
        <DialogTitle>Remove repository</DialogTitle>
        <DialogContent>
          <DialogContentText id="responsive-dialog-story-description">
            The repository is removed from Borg UI. Its archives stay where they are.
          </DialogContentText>
        </DialogContent>
      </>
    ),
    footer: (
      <DialogActions>
        <Button>Cancel</Button>
        <Button variant="contained">Remove</Button>
      </DialogActions>
    ),
  },
}
export default meta

type Story = StoryObj<typeof ResponsiveDialog>

/** A centered dialog, named by its DialogTitle. */
export const Default: Story = {}

/** Below `md` it is a bottom sheet, with the same accessible name and description. */
export const Mobile: Story = {
  globals: { viewport: { value: 'mobile1' } },
}
