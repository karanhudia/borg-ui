import { Box, Typography, alpha, useTheme } from '@mui/material'
import { MousePointerClick } from 'lucide-react'

/** What the history pane shows before a file is picked. */
export default function HistoryPanePrompt({ message }: { message: string }) {
  const theme = useTheme()
  return (
    <Box
      sx={{
        height: '100%',
        minHeight: 220,
        display: 'flex',
        flexDirection: 'column',
        alignItems: 'center',
        justifyContent: 'center',
        textAlign: 'center',
        gap: 1.5,
        color: 'text.secondary',
      }}
    >
      <Box
        sx={{
          width: 44,
          height: 44,
          borderRadius: 2,
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'center',
          color: 'primary.main',
          bgcolor: alpha(theme.palette.primary.main, theme.palette.mode === 'dark' ? 0.16 : 0.08),
        }}
      >
        <MousePointerClick size={20} />
      </Box>
      <Typography variant="body2" sx={{ maxWidth: 280 }}>
        {message}
      </Typography>
    </Box>
  )
}
