import { useTranslation } from 'react-i18next'
import {
  Accordion,
  AccordionDetails,
  AccordionSummary,
  Box,
  TextField,
  Typography,
} from '@mui/material'
import { ChevronDown } from 'lucide-react'
import CompressionSettings from '../CompressionSettings'
import IndexModeSettings from '../repositories/IndexModeSettings'
import { uploadRatelimitSupported } from '../../utils/uploadRatelimit'
import type { IndexMode } from '../../types/operations'

export interface RepositoryPerformanceStepData {
  compression: string
  remotePath: string
  customFlags: string
  uploadRatelimitMb: string
  indexMode: IndexMode
  historyIndexExcludes: string[]
}

interface WizardStepRepositoryPerformanceProps {
  repositoryId?: number | null
  /** Borg 2 has no upload limit (2.0.0b22 removed --upload-ratelimit),
   * except behind rclone, which applies it as its bandwidth limit. */
  borgVersion?: 1 | 2
  repositoryPath?: string
  repositoryMode: 'full' | 'observe'
  data: RepositoryPerformanceStepData
  onChange: (data: Partial<RepositoryPerformanceStepData>) => void
}

export default function WizardStepRepositoryPerformance({
  repositoryId,
  borgVersion = 1,
  repositoryPath,
  repositoryMode,
  data,
  onChange,
}: WizardStepRepositoryPerformanceProps) {
  const { t } = useTranslation()
  const full = repositoryMode === 'full'
  const uploadLimitSupported = uploadRatelimitSupported(borgVersion, repositoryPath)
  // Opened when something in it is already set, so an edit never hides a value.
  const expertInUse =
    !!data.remotePath ||
    !!data.customFlags ||
    data.indexMode !== 'full' ||
    data.historyIndexExcludes.length > 0

  return (
    <Box sx={{ display: 'flex', flexDirection: 'column', gap: 3 }}>
      <CompressionSettings
        value={data.compression}
        onChange={(value) => onChange({ compression: value })}
      />

      {full && (
        <TextField
          label={t('advancedRepositoryOptions.uploadSpeedLimit')}
          value={uploadLimitSupported ? data.uploadRatelimitMb : ''}
          onChange={(e) => onChange({ uploadRatelimitMb: e.target.value })}
          type="number"
          fullWidth
          disabled={!uploadLimitSupported}
          helperText={
            !uploadLimitSupported
              ? t('advancedRepositoryOptions.uploadSpeedLimitBorg2')
              : borgVersion === 2
                ? t('advancedRepositoryOptions.uploadSpeedLimitRclone')
                : t('advancedRepositoryOptions.uploadSpeedLimitHint')
          }
          slotProps={{ htmlInput: { min: 0, step: 0.1 } }}
        />
      )}

      <Accordion
        defaultExpanded={expertInUse}
        disableGutters
        variant="outlined"
        sx={{ borderRadius: 2, '&::before': { display: 'none' } }}
      >
        <AccordionSummary expandIcon={<ChevronDown size={18} />}>
          <Box>
            <Typography variant="subtitle2" sx={{ fontWeight: 600 }}>
              {t('repositoryPerformance.expertTitle')}
            </Typography>
            <Typography variant="caption" sx={{ color: 'text.secondary' }}>
              {t('repositoryPerformance.expertSubtitle')}
            </Typography>
          </Box>
        </AccordionSummary>
        <AccordionDetails sx={{ display: 'flex', flexDirection: 'column', gap: 2.5, pt: 1 }}>
          <TextField
            label={t('advancedRepositoryOptions.remoteBorgPath')}
            value={data.remotePath}
            onChange={(e) => onChange({ remotePath: e.target.value })}
            placeholder="/usr/local/bin/borg"
            fullWidth
            helperText={t('advancedRepositoryOptions.remoteBorgPathHint')}
          />

          {full && (
            <TextField
              label={t('advancedRepositoryOptions.customFlags')}
              value={data.customFlags}
              onChange={(e) => onChange({ customFlags: e.target.value })}
              placeholder="--stats --list --filter AME"
              fullWidth
              helperText={t('advancedRepositoryOptions.customFlagsHint')}
            />
          )}

          {/* Spec 6.8 makes the mode a decision about a repository that exists,
              and PUT is the only route that accepts it, so it is offered when
              editing rather than at creation. */}
          {repositoryId != null && (
            <IndexModeSettings
              mode={data.indexMode}
              excludes={data.historyIndexExcludes}
              onModeChange={(indexMode) => onChange({ indexMode })}
              onExcludesChange={(historyIndexExcludes) => onChange({ historyIndexExcludes })}
            />
          )}
        </AccordionDetails>
      </Accordion>
    </Box>
  )
}
