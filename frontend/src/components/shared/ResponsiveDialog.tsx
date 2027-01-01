import { useTheme, useMediaQuery, Dialog, SwipeableDrawer, Box, IconButton } from '@mui/material'
import Close from '@mui/icons-material/Close'
import type { DialogProps, SxProps, Theme } from '@mui/material'
import { useId } from 'react'
import type { ReactNode } from 'react'

type ResponsiveDialogProps = DialogProps & {
  /** On mobile: rendered in a sticky bar above the safe-area inset, outside the scroll area.
   *  On desktop: rendered as a direct child of Dialog (place DialogActions here). */
  footer?: ReactNode
  /** Mobile-only sx merged into the SwipeableDrawer's Paper. Use to set things like
   *  `height` or `minHeight` so the bottom sheet has a consistent size across views.
   *  The drawer's default borderRadius / display / maxHeight stay in place unless
   *  explicitly overridden here. */
  mobilePaperSx?: SxProps<Theme>
  /** Desktop-only Paper slot props (mobile uses mobilePaperSx). A convenience
   *  alias forwarded to the Dialog's `paper` slot — MUI 9 replaced the old
   *  top-level `PaperProps` with `slotProps.paper`. */
  PaperProps?: NonNullable<DialogProps['slotProps']>['paper']
}

const PassThrough = ({ children }: { children?: ReactNode }) => children

// DialogTitle takes its id from MUI's DialogContext, which only Dialog provides and
// MUI does not export. With pass-through slots, Dialog adds that context and no DOM.
const contextOnlySlots = {
  root: PassThrough,
  transition: PassThrough,
  container: PassThrough,
  paper: PassThrough,
}

export default function ResponsiveDialog({
  open,
  onClose,
  children,
  footer,
  // maxWidth, fullWidth, PaperProps, TransitionProps, and other DialogProps spread to <Dialog>
  // via ...rest — silently ignored on mobile, except for mobilePaperSx (see prop docs)
  // and the aria-* props that name and describe the dialog.
  maxWidth,
  fullWidth,
  mobilePaperSx,
  PaperProps,
  slotProps,
  ...rest
}: ResponsiveDialogProps) {
  const theme = useTheme()
  const isMobile = useMediaQuery(theme.breakpoints.down('md'))
  const generatedTitleId = useId()

  if (isMobile) {
    const ariaLabel = rest['aria-label']
    const titleId = rest['aria-labelledby'] ?? generatedTitleId
    return (
      <SwipeableDrawer
        anchor="bottom"
        open={open}
        onClose={onClose ? (e) => onClose(e, 'backdropClick') : () => {}}
        // Note: SwipeableDrawer doesn't expose close reason, so 'backdropClick' is used
        // for all close events (including swipe-to-dismiss). This means dialogs that
        // distinguish 'escapeKeyDown' to prevent accidental close will behave incorrectly
        // on mobile.
        onOpen={() => {}}
        disableSwipeToOpen
        disableDiscovery
        ModalProps={{ keepMounted: false }}
        slotProps={{
          paper: {
            'aria-label': ariaLabel,
            // aria-labelledby beats aria-label, so leave the generated id out when a label is given.
            'aria-labelledby': ariaLabel ? rest['aria-labelledby'] : titleId,
            'aria-describedby': rest['aria-describedby'],
            sx: [
              {
                borderRadius: '16px 16px 0 0',
                maxHeight: '90vh',
                display: 'flex',
                flexDirection: 'column',
              },
              ...(Array.isArray(mobilePaperSx)
                ? mobilePaperSx
                : mobilePaperSx
                  ? [mobilePaperSx]
                  : []),
            ],
          },
        }}
      >
        {/* Drag handle row with X close button */}
        <Box
          data-testid="drag-handle"
          sx={{
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'center',
            height: 44,
            flexShrink: 0,
            position: 'relative',
          }}
        >
          <Box sx={{ width: 32, height: 4, borderRadius: 2, bgcolor: 'divider' }} />
          {onClose && (
            <IconButton
              size="small"
              onClick={(e) => onClose(e, 'backdropClick')}
              aria-label="close"
              sx={{ position: 'absolute', right: 8, color: 'text.secondary' }}
            >
              <Close fontSize="small" />
            </IconButton>
          )}
        </Box>

        {/* Scrollable content — overscroll-behavior prevents pull-to-refresh */}
        <Box sx={{ overflowY: 'auto', flex: 1, overscrollBehavior: 'contain' }}>
          <Dialog open aria-labelledby={titleId} slots={contextOnlySlots}>
            {children}
          </Dialog>
        </Box>

        {/* Sticky footer — always visible above safe area, outside scroll */}
        {footer && (
          <Box
            data-testid="responsive-dialog-footer"
            sx={{
              flexShrink: 0,
              borderTop: 1,
              borderColor: 'divider',
              pb: 'env(safe-area-inset-bottom, 0px)',
            }}
          >
            {footer}
          </Box>
        )}
      </SwipeableDrawer>
    )
  }

  return (
    <Dialog
      open={open}
      onClose={onClose}
      maxWidth={maxWidth}
      fullWidth={fullWidth}
      {...rest}
      slotProps={{ ...slotProps, paper: PaperProps ?? slotProps?.paper }}
    >
      {children}
      {footer}
    </Dialog>
  )
}
