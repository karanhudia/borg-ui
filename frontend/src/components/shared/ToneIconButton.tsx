import { IconButton, Tooltip, alpha, useTheme } from '@mui/material'
import type { LucideIcon } from 'lucide-react'
import { toneColor, type Tone } from './tones'

interface ToneIconButtonProps {
  icon: LucideIcon
  /** Names the action for the tooltip and for screen readers. */
  label: string
  tone: Tone
  onClick: () => void
  /** The row's main action: tinted at rest, not only on hover. */
  emphasis?: boolean
  disabled?: boolean
  /** Why the action is disabled, shown in place of the label. */
  disabledReason?: string
}

/** A square icon action in a tone, the same shape the repository and backup
 *  plan cards use for their row actions. */
export default function ToneIconButton({
  icon: Icon,
  label,
  tone,
  onClick,
  emphasis = false,
  disabled = false,
  disabledReason,
}: ToneIconButtonProps) {
  const theme = useTheme()
  const isDark = theme.palette.mode === 'dark'
  const color = toneColor(theme, tone)
  // On dark the 300 shade keeps the glyph at 3:1 over the tint.
  const ink = isDark ? theme.palette[tone].light : color
  return (
    <Tooltip title={disabled && disabledReason ? disabledReason : label} arrow>
      {/* A disabled button fires no hover: the span carries the tooltip. */}
      <span>
        <IconButton
          aria-label={label}
          onClick={onClick}
          disabled={disabled}
          sx={{
            width: { xs: 40, md: 32 },
            height: { xs: 40, md: 32 },
            borderRadius: 1.5,
            color: emphasis ? ink : alpha(ink, 0.8),
            bgcolor: emphasis ? alpha(color, isDark ? 0.16 : 0.1) : 'transparent',
            transition: 'background-color 150ms ease-out, color 150ms ease-out',
            '&:hover': { color: ink, bgcolor: alpha(color, isDark ? 0.22 : 0.14) },
            '&.Mui-focusVisible': { outline: `2px solid ${alpha(color, 0.6)}`, outlineOffset: 1 },
            '&.Mui-disabled': { opacity: 0.32, color: ink },
          }}
        >
          <Icon size={16} />
        </IconButton>
      </span>
    </Tooltip>
  )
}
