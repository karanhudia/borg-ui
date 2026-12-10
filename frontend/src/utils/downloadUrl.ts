import { toast } from 'react-hot-toast'
import i18n from '../i18n'
import { buildDownloadUrl } from '@/services/remoteBackends/gateway'

export {
  API_BASE_URL,
  buildApiUrl,
  buildDownloadUrl,
  getApiBaseUrl,
} from '@/services/remoteBackends/gateway'

type DownloadParams = Parameters<typeof buildDownloadUrl>[1]

/**
 * Hands a download URL to `open`. The URL needs a token from the server; when
 * that request fails there is nothing to open and the user gets a message.
 */
export async function startDownload(
  path: string,
  params: DownloadParams,
  open: (url: string) => void
): Promise<void> {
  let url: string
  try {
    url = await buildDownloadUrl(path, params)
  } catch {
    toast.error(i18n.t('archiveContents.failedToDownloadFile'))
    return
  }
  open(url)
}

/**
 * Opens a download URL in a new tab. The tab is opened first, while the click
 * still counts as a user gesture; the URL needs a token from the server.
 */
export async function openDownloadInNewTab(path: string, params?: DownloadParams): Promise<void> {
  const tab = window.open('', '_blank')
  let opened = false
  await startDownload(path, params, (url) => {
    opened = true
    if (tab) {
      tab.opener = null
      tab.location.href = url
    } else {
      window.location.assign(url)
    }
  })
  if (!opened) tab?.close()
}
