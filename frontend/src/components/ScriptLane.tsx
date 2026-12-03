import { useState, type ReactNode } from 'react'
import { useTranslation } from 'react-i18next'
import {
  Box,
  Button,
  Chip,
  CircularProgress,
  IconButton,
  Menu,
  MenuItem,
  Tooltip,
  Typography,
} from '@mui/material'
import { AlertTriangle, ChevronDown, FileCode, MoreHorizontal, Plus } from 'lucide-react'

export interface ScriptLaneAction {
  label: string
  onClick: () => void
}

interface ScriptLaneProps {
  title: string
  /** One action renders a plain Add button, several an Add menu, none no button. */
  actions: ScriptLaneAction[]
  /** Shown under the rows, e.g. why library scripts are not offered yet. */
  note?: string
  isEmpty: boolean
  children?: ReactNode
}

/** One hook point (before backup, after restore, ...) and the scripts that run there. */
export function ScriptLane({ title, actions, note, isEmpty, children }: ScriptLaneProps) {
  const { t } = useTranslation()
  const [menuAnchor, setMenuAnchor] = useState<HTMLElement | null>(null)

  return (
    <Box
      component="section"
      aria-label={title}
      sx={{ border: 1, borderColor: 'divider', borderRadius: 2, p: 1.5 }}
    >
      <Box
        sx={{
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'space-between',
          gap: 1,
          mb: 1,
          minHeight: 32,
        }}
      >
        <Typography variant="subtitle2" sx={{ fontWeight: 600 }}>
          {title}
        </Typography>
        {actions.length > 0 && (
          <>
            <Button
              size="small"
              startIcon={<Plus size={14} />}
              endIcon={actions.length > 1 ? <ChevronDown size={14} /> : undefined}
              onClick={(event) =>
                actions.length > 1 ? setMenuAnchor(event.currentTarget) : actions[0].onClick()
              }
              aria-haspopup={actions.length > 1 ? 'menu' : undefined}
            >
              {t('repositoryScriptsSection.add')}
            </Button>
            <Menu
              anchorEl={menuAnchor}
              open={menuAnchor !== null}
              onClose={() => setMenuAnchor(null)}
            >
              {actions.map((action) => (
                <MenuItem
                  key={action.label}
                  onClick={() => {
                    setMenuAnchor(null)
                    action.onClick()
                  }}
                >
                  {action.label}
                </MenuItem>
              ))}
            </Menu>
          </>
        )}
      </Box>

      <Box sx={{ display: 'flex', flexDirection: 'column', gap: 0.75 }}>
        {children}
        {isEmpty && (
          <Typography variant="body2" sx={{ color: 'text.secondary', py: 0.5 }}>
            {t('repositoryScriptsSection.empty')}
          </Typography>
        )}
      </Box>

      {note && (
        <Typography variant="caption" sx={{ color: 'text.secondary', display: 'block', mt: 1 }}>
          {note}
        </Typography>
      )}
    </Box>
  )
}

export interface ScriptRowMenuAction {
  label: string
  onClick: () => void
  destructive?: boolean
}

interface ScriptRowProps {
  name: string
  /** Order, timeout and failure behaviour in one line of plain text. */
  caption: string
  /** The only chips a row carries: things that need attention. */
  warnings?: { label: string; tooltip?: string }[]
  primaryAction?: { label: string; icon: ReactNode; onClick: () => void }
  menuActions?: ScriptRowMenuAction[]
  busy?: boolean
}

export function ScriptRow({
  name,
  caption,
  warnings = [],
  primaryAction,
  menuActions = [],
  busy = false,
}: ScriptRowProps) {
  const { t } = useTranslation()
  const [menuAnchor, setMenuAnchor] = useState<HTMLElement | null>(null)

  return (
    <Box
      sx={{
        display: 'flex',
        alignItems: 'center',
        gap: 1.25,
        px: 1.25,
        py: 0.75,
        borderRadius: 1.5,
        bgcolor: 'action.hover',
      }}
    >
      <FileCode size={16} style={{ flexShrink: 0, opacity: 0.6 }} />
      <Box sx={{ minWidth: 0, flex: 1 }}>
        <Typography variant="body2" noWrap title={name} sx={{ fontWeight: 500 }}>
          {name}
        </Typography>
        <Typography
          variant="caption"
          noWrap
          title={caption}
          sx={{ color: 'text.secondary', display: 'block' }}
        >
          {caption}
        </Typography>
      </Box>

      {warnings.map((warning) => (
        <Tooltip key={warning.label} title={warning.tooltip ?? ''}>
          <Chip
            icon={<AlertTriangle size={12} />}
            label={warning.label}
            size="small"
            color="warning"
            variant="outlined"
            sx={{ height: 22, fontSize: '0.7rem', flexShrink: 0 }}
          />
        </Tooltip>
      ))}

      {primaryAction && (
        <Tooltip title={primaryAction.label}>
          <IconButton size="small" aria-label={primaryAction.label} onClick={primaryAction.onClick}>
            {primaryAction.icon}
          </IconButton>
        </Tooltip>
      )}

      {busy ? (
        <CircularProgress size={16} sx={{ m: 0.75 }} />
      ) : (
        menuActions.length > 0 && (
          <>
            <IconButton
              size="small"
              aria-label={t('repositoryScriptsSection.moreActions', { name })}
              aria-haspopup="menu"
              onClick={(event) => setMenuAnchor(event.currentTarget)}
            >
              <MoreHorizontal size={16} />
            </IconButton>
            <Menu
              anchorEl={menuAnchor}
              open={menuAnchor !== null}
              onClose={() => setMenuAnchor(null)}
            >
              {menuActions.map((action) => (
                <MenuItem
                  key={action.label}
                  onClick={() => {
                    setMenuAnchor(null)
                    action.onClick()
                  }}
                  sx={action.destructive ? { color: 'error.main' } : undefined}
                >
                  {action.label}
                </MenuItem>
              ))}
            </Menu>
          </>
        )
      )}
    </Box>
  )
}
