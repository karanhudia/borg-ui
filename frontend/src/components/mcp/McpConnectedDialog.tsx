import { useMemo, useState } from 'react'
import {
  Alert,
  Box,
  Button,
  DialogActions,
  DialogContent,
  DialogTitle,
  IconButton,
  Stack,
  Tab,
  Tabs,
  Tooltip,
  Typography,
} from '@mui/material'
import { Check, Copy } from 'lucide-react'
import { toast } from 'react-hot-toast'
import { useTranslation } from 'react-i18next'
import { copyText } from '../../utils/clipboard'
import ResponsiveDialog from '../shared/ResponsiveDialog'
import { buildClientSnippets } from './clientSnippets'

interface McpConnectedDialogProps {
  open: boolean
  token: string
  endpointUrl: string
  onClose: () => void
}

const codeSx = {
  m: 0,
  p: 1.5,
  borderRadius: 1.5,
  border: '1px solid',
  borderColor: 'divider',
  bgcolor: 'action.hover',
  fontFamily: 'monospace',
  fontSize: '0.8125rem',
  whiteSpace: 'pre-wrap',
  wordBreak: 'break-all',
  overflowX: 'auto',
} as const

/** Read by screen readers, not drawn. */
const visuallyHidden = {
  position: 'absolute',
  width: 1,
  height: 1,
  overflow: 'hidden',
  clip: 'rect(0 0 0 0)',
  whiteSpace: 'nowrap',
} as const

interface CopyableCodeProps {
  code: string
  copied: boolean
  /** Accessible name and tooltip before copying. */
  label: string
  copiedLabel: string
  onCopy: () => void
  block?: boolean
}

/** Code with its copy button inside the box, top right. */
function CopyableCode({ code, copied, label, copiedLabel, onCopy, block }: CopyableCodeProps) {
  return (
    <Box sx={{ position: 'relative' }}>
      <Box
        component={block ? 'pre' : 'code'}
        sx={{ ...codeSx, display: 'block', pr: 7, minHeight: 44 }}
      >
        {code}
      </Box>
      <Tooltip title={copied ? copiedLabel : label}>
        <IconButton
          aria-label={copied ? copiedLabel : label}
          onClick={onCopy}
          size="small"
          sx={{ position: 'absolute', top: 4, right: 4, width: 36, height: 36 }}
        >
          {copied ? <Check size={16} /> : <Copy size={16} />}
        </IconButton>
      </Tooltip>
      {/* The copy fallback on plain HTTP moves focus off the button, so its
          new name alone may go unannounced. */}
      <Box role="status" sx={visuallyHidden}>
        {copied ? copiedLabel : ''}
      </Box>
    </Box>
  )
}

/** The token, once, and how to connect each client. */
export default function McpConnectedDialog({
  open,
  token,
  endpointUrl,
  onClose,
}: McpConnectedDialogProps) {
  const { t } = useTranslation()
  const snippets = useMemo(() => buildClientSnippets(endpointUrl, token), [endpointUrl, token])
  const [tab, setTab] = useState(0)
  const [copied, setCopied] = useState<string | null>(null)
  const [tokenCopied, setTokenCopied] = useState(false)
  const [confirmClose, setConfirmClose] = useState(false)

  const copy = async (key: string, text: string) => {
    if (!(await copyText(text))) {
      toast.error(t('common.errors.copyFailed'))
      return
    }
    // Copying a snippet copies the token inside it too.
    setTokenCopied(true)
    setCopied(key)
    setTimeout(() => setCopied((current) => (current === key ? null : current)), 2000)
  }

  const requestClose = () => (tokenCopied ? onClose() : setConfirmClose(true))
  const snippet = snippets[tab]

  return (
    <>
      <ResponsiveDialog
        open={open}
        onClose={requestClose}
        maxWidth="md"
        fullWidth
        footer={
          <DialogActions sx={{ px: 3, pb: 2 }}>
            <Button variant="contained" onClick={requestClose}>
              {t('mcp.connected.done')}
            </Button>
          </DialogActions>
        }
      >
        <DialogTitle>{t('mcp.connected.title')}</DialogTitle>
        <DialogContent>
          <Stack spacing={2.5} sx={{ pt: 1 }}>
            <Alert severity="warning">{t('mcp.connected.once')}</Alert>
            <Stack spacing={1}>
              <Typography variant="subtitle2">{t('mcp.connected.tokenLabel')}</Typography>
              <CopyableCode
                code={token}
                copied={copied === 'token'}
                label={t('mcp.connected.copyToken')}
                copiedLabel={t('mcp.connected.copied')}
                onCopy={() => copy('token', token)}
              />
            </Stack>
            <Stack spacing={1}>
              <Typography variant="subtitle2">{t('mcp.connected.connectTitle')}</Typography>
              <Tabs
                value={tab}
                onChange={(_, next) => setTab(next)}
                variant="scrollable"
                allowScrollButtonsMobile
              >
                {snippets.map((s) => (
                  <Tab key={s.id} label={s.label ?? t('mcp.connected.generic')} />
                ))}
              </Tabs>
              <Typography variant="body2" color="text.secondary">
                {snippet.id === 'generic'
                  ? t('mcp.connected.genericHint')
                  : snippet.where
                    ? t('mcp.connected.pasteInto', { file: snippet.where })
                    : t('mcp.connected.runInTerminal')}
              </Typography>
              <CopyableCode
                block
                code={snippet.code}
                copied={copied === snippet.id}
                label={t('mcp.connected.copySnippet')}
                copiedLabel={t('mcp.connected.copied')}
                onCopy={() => copy(snippet.id, snippet.code)}
              />
            </Stack>
          </Stack>
        </DialogContent>
      </ResponsiveDialog>
      <ResponsiveDialog
        open={confirmClose}
        onClose={() => setConfirmClose(false)}
        maxWidth="xs"
        fullWidth
        footer={
          <DialogActions sx={{ px: 3, pb: 2 }}>
            <Button onClick={() => setConfirmClose(false)}>{t('mcp.connected.keepOpen')}</Button>
            <Button
              color="error"
              onClick={() => {
                setConfirmClose(false)
                onClose()
              }}
            >
              {t('mcp.connected.closeAnyway')}
            </Button>
          </DialogActions>
        }
      >
        <DialogTitle>{t('mcp.connected.closeConfirmTitle')}</DialogTitle>
        <DialogContent>
          <Typography variant="body2">{t('mcp.connected.closeConfirmBody')}</Typography>
        </DialogContent>
      </ResponsiveDialog>
    </>
  )
}
