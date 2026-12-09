import { useEffect, useRef, useState } from 'react'
import { Box, IconButton, useMediaQuery, useTheme } from '@mui/material'
import SearchIcon from '@mui/icons-material/Search'
import CloseIcon from '@mui/icons-material/Close'
import { useTranslation } from 'react-i18next'
import { useNavigate } from 'react-router-dom'
import SearchBox from '../shared/SearchBox'
import { useTabEnablement } from '../../context/AppContext'

const isMac = typeof navigator !== 'undefined' && /Mac|iPhone|iPad/.test(navigator.platform)

/** The header's way into universal search (spec 6.5): Enter opens
 *  /search?q=, ⌘K or Ctrl+K focuses it from anywhere. Below `lg` it is an
 *  icon button that opens the field: under that width the sidebar, target
 *  switcher and buttons leave the header no room for a fixed 300px field. */
export function HeaderSearchFieldControl({ enabled = true }: { enabled?: boolean }) {
  const { t } = useTranslation()
  const theme = useTheme()
  const compact = useMediaQuery(theme.breakpoints.down('lg'))
  const navigate = useNavigate()
  const inputRef = useRef<HTMLInputElement>(null)
  const [value, setValue] = useState('')
  const [open, setOpen] = useState(false)
  // A field in use stays open across the breakpoint.
  const showField = !compact || open || value !== ''

  useEffect(() => {
    if (!enabled) return
    const onKey = (event: KeyboardEvent) => {
      if (event.key.toLowerCase() !== 'k' || !(event.metaKey || event.ctrlKey)) return
      event.preventDefault()
      setOpen(true)
      inputRef.current?.focus()
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [enabled])

  useEffect(() => {
    if (open) inputRef.current?.focus()
  }, [open])

  if (!enabled) return null

  if (!showField) {
    return (
      <IconButton
        color="inherit"
        aria-label={t('search.openSearch')}
        onClick={() => setOpen(true)}
        sx={{ mr: 1 }}
      >
        <SearchIcon />
      </IconButton>
    )
  }

  // Clears too: the overlay covers the header's other controls, so closing
  // must not leave a draft that keeps it open.
  const close = () => {
    setValue('')
    setOpen(false)
    inputRef.current?.blur()
  }

  const submit = (event: React.FormEvent) => {
    event.preventDefault()
    const term = value.trim()
    if (!term) return
    navigate(`/search?q=${encodeURIComponent(term)}`)
    setValue('')
    setOpen(false)
    inputRef.current?.blur()
  }

  return (
    <Box
      component="form"
      role="search"
      onSubmit={submit}
      onFocus={() => setOpen(true)}
      onKeyDown={(event: React.KeyboardEvent) => {
        if (event.key === 'Escape') close()
      }}
      // Opened from the icon it covers the toolbar, so its width never
      // depends on what the other header controls leave over.
      sx={
        compact
          ? {
              position: 'absolute',
              inset: 0,
              px: { xs: 2, sm: 3 },
              display: 'flex',
              alignItems: 'center',
              zIndex: 1,
              bgcolor: 'background.default',
              '& > *': { flex: 1 },
            }
          : { width: 300, mr: 1.5 }
      }
    >
      <SearchBox
        value={value}
        onChange={setValue}
        placeholder={t('search.placeholder')}
        inputRef={inputRef}
        onBlur={() => !value && setOpen(false)}
        endAdornment={
          compact ? (
            <IconButton size="small" aria-label={t('search.close')} onClick={close} edge="end">
              <CloseIcon fontSize="small" />
            </IconButton>
          ) : (
            <Box
              component="kbd"
              aria-hidden
              sx={{
                fontFamily: 'inherit',
                fontSize: '0.75rem',
                color: 'text.secondary',
                border: 1,
                borderColor: 'divider',
                borderRadius: 1,
                px: 0.75,
                lineHeight: 1.6,
                flexShrink: 0,
              }}
            >
              {isMac ? '⌘K' : 'Ctrl K'}
            </Box>
          )
        }
      />
    </Box>
  )
}

/** Shown only to users who can open Archives, since that is what it searches. */
export default function HeaderSearchField() {
  const { tabEnablement } = useTabEnablement()
  return <HeaderSearchFieldControl enabled={!!tabEnablement.archives} />
}
