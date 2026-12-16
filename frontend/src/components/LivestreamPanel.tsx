/**
 * Livestream health panel: ATEM stream state, timer, bitrate, a cache meter
 * with time-to-full, firing rules with the likely cause, and an on-demand
 * layered troubleshoot (GET /atem/troubleshoot). Data comes from the shared
 * LivestreamHealthProvider poll.
 *
 * Meter: the fill carries severity (primary -> warning -> error), the track
 * is a lighter tint of the same color, and the state is always spelled out
 * with an icon and a word, never color alone.
 */

import React, { useState } from 'react'
import Alert from '@mui/material/Alert'
import AlertTitle from '@mui/material/AlertTitle'
import Box from '@mui/material/Box'
import Button from '@mui/material/Button'
import Card from '@mui/material/Card'
import CardContent from '@mui/material/CardContent'
import CardHeader from '@mui/material/CardHeader'
import Chip from '@mui/material/Chip'
import CircularProgress from '@mui/material/CircularProgress'
import Dialog from '@mui/material/Dialog'
import DialogActions from '@mui/material/DialogActions'
import DialogContent from '@mui/material/DialogContent'
import DialogTitle from '@mui/material/DialogTitle'
import FormControlLabel from '@mui/material/FormControlLabel'
import LinearProgress from '@mui/material/LinearProgress'
import Stack from '@mui/material/Stack'
import Switch from '@mui/material/Switch'
import Typography from '@mui/material/Typography'
import { alpha, useTheme } from '@mui/material/styles'
import CheckCircleIcon from '@mui/icons-material/CheckCircle'
import ErrorIcon from '@mui/icons-material/Error'
import WarningAmberIcon from '@mui/icons-material/WarningAmber'
import PauseCircleIcon from '@mui/icons-material/PauseCircle'
import LiveTvIcon from '@mui/icons-material/LiveTv'

import { livestreamAPI, type LivestreamReport, type StreamFault, type TroubleshootResult } from '@/api/livestream'
import { useLivestreamHealth } from '@/hooks/useLivestreamHealth'

type Tone = 'primary' | 'warning' | 'error'

/** Severity of the cache meter: thresholds come from the backend monitor. */
export function cacheTone(report: LivestreamReport): Tone {
  const cache = report.telemetry?.cache_used ?? 0
  const { cache_warn = 0.5, cache_critical = 0.8 } = report.thresholds ?? {}
  if (cache >= cache_critical || report.rules.some((r) => r.rule === 'ATEM-004' || r.rule === 'ATEM-003')) return 'error'
  if (cache >= cache_warn || report.rules.some((r) => r.rule === 'ATEM-008' || r.rule === 'ATEM-002')) return 'warning'
  return 'primary'
}

function streamStateLabel(report: LivestreamReport): string {
  const state = report.telemetry?.state
  if (state === 'streaming') return 'ON AIR'
  if (state === 'connecting') return 'CONNECTING'
  if (state === 'stopping') return 'STOPPING'
  return report.telemetry?.on_air ? 'ON AIR' : 'OFF AIR'
}

function LevelChip({ report }: { report: LivestreamReport | null }) {
  if (!report || !report.telemetry) return <Chip size="small" label="NO DATA" sx={{ mt: 1, mr: 1 }} />
  if (report.level === 'critical')
    return <Chip size="small" color="error" icon={<ErrorIcon />} label="CRITICAL" sx={{ mt: 1, mr: 1 }} />
  if (report.level === 'warning')
    return <Chip size="small" color="warning" icon={<WarningAmberIcon />} label="WARNING" sx={{ mt: 1, mr: 1 }} />
  if (!report.telemetry.on_air) return <Chip size="small" icon={<PauseCircleIcon />} label="OFF AIR" sx={{ mt: 1, mr: 1 }} />
  return <Chip size="small" color="success" icon={<CheckCircleIcon />} label="HEALTHY" sx={{ mt: 1, mr: 1 }} />
}

function Stat({ label, value }: { label: string; value: string }) {
  return (
    <Box>
      <Typography variant="caption" color="text.secondary" sx={{ display: 'block' }}>
        {label}
      </Typography>
      <Typography variant="body2" sx={{ fontVariantNumeric: 'tabular-nums', fontWeight: 600 }}>
        {value}
      </Typography>
    </Box>
  )
}

export function CacheMeter({ report }: { report: LivestreamReport }) {
  const theme = useTheme()
  const tone = cacheTone(report)
  const color = theme.palette[tone].main
  const pct = Math.round((report.telemetry?.cache_used ?? 0) * 100)
  const eta = report.cache_trend?.seconds_to_full
  const word = tone === 'error' ? 'Critical' : tone === 'warning' ? 'Filling' : 'Normal'
  const Icon = tone === 'error' ? ErrorIcon : tone === 'warning' ? WarningAmberIcon : CheckCircleIcon
  return (
    <Box>
      <Stack direction="row" sx={{ justifyContent: 'space-between', alignItems: 'center', mb: 0.5 }}>
        <Typography variant="body2">Stream cache</Typography>
        <Stack direction="row" spacing={0.5} sx={{ alignItems: 'center' }}>
          <Icon sx={{ fontSize: 16, color }} />
          <Typography variant="body2" sx={{ fontVariantNumeric: 'tabular-nums' }}>
            {word} · {pct}%{eta != null && pct < 100 ? ` · full in ~${Math.round(eta)}s` : ''}
          </Typography>
        </Stack>
      </Stack>
      <LinearProgress
        variant="determinate"
        value={pct}
        aria-label={`Stream cache ${pct}% (${word})`}
        sx={{
          height: 8,
          borderRadius: 4,
          bgcolor: alpha(color, 0.2),
          '& .MuiLinearProgress-bar': { bgcolor: color, borderRadius: 4 },
        }}
      />
    </Box>
  )
}

const FAULTS: { fault: StreamFault; label: string }[] = [
  { fault: 'outbound_blocked', label: 'Stall (Dec incident)' },
  { fault: 'slow_upload', label: 'Slow upload' },
  { fault: 'key_missing', label: 'Missing key' },
  { fault: 'none', label: 'Clear' },
]

export function LivestreamPanel() {
  const { report, error, desktopAlerts, setDesktopAlerts, refresh } = useLivestreamHealth()
  const [troubleshoot, setTroubleshoot] = useState<TroubleshootResult | null>(null)
  const [troubleshootError, setTroubleshootError] = useState<string | null>(null)
  const [running, setRunning] = useState(false)
  const [open, setOpen] = useState(false)

  const runTroubleshoot = async () => {
    setOpen(true)
    setRunning(true)
    setTroubleshootError(null)
    try {
      setTroubleshoot(await livestreamAPI.troubleshoot())
    } catch (e) {
      setTroubleshoot(null)
      setTroubleshootError(e instanceof Error ? e.message : 'failed')
    } finally {
      setRunning(false)
    }
  }

  const simulate = async (fault: StreamFault) => {
    await livestreamAPI.simulateFault(fault)
    await refresh()
  }

  const t = report?.telemetry
  const mbps = t ? (t.encoding_bitrate_bps / 1_000_000).toFixed(1) : '0.0'
  const since = report?.level_since ? new Date(report.level_since).toLocaleTimeString() : null

  return (
    <Card id="livestream-panel" sx={{ scrollMarginTop: 72 }}>
      <CardHeader
        avatar={<LiveTvIcon color="primary" />}
        title="Livestream"
        subheader={t ? `${t.service_name || 'Custom'}${t.url_host ? ` · ${t.url_host}` : ''}` : undefined}
        titleTypographyProps={{ variant: 'subtitle2' }}
        action={<LevelChip report={report} />}
      />
      <CardContent>
        <Stack spacing={2}>
          {error && !report && <Alert severity="info">Livestream health unavailable ({error}).</Alert>}
          {report?.unsupported && <Alert severity="warning">{report.unsupported}</Alert>}
          {report && !report.enabled && <Alert severity="info">Livestream monitoring is disabled (STREAM_HEALTH_ENABLED).</Alert>}

          {report && t && (
            <>
              <Box
                sx={{
                  display: 'grid',
                  gridTemplateColumns: 'repeat(3, 1fr)',
                  gap: 1,
                }}
              >
                <Stat label="State" value={streamStateLabel(report)} />
                <Stat label="Timer" value={t.timecode || '--:--:--'} />
                <Stat label="Bitrate" value={`${mbps} Mbps`} />
              </Box>
              <CacheMeter report={report} />
              {!t.key_configured && (
                <Alert severity="error" variant="outlined">
                  No stream key on the ATEM. Paste it in ATEM Software Control, then File &gt; Save Startup State.
                </Alert>
              )}
            </>
          )}

          {report && report.level !== 'ok' && (
            <Alert severity={report.level === 'critical' ? 'error' : 'warning'} data-testid="livestream-diagnosis">
              <AlertTitle>
                {report.diagnosis.summary}
                {since ? ` (since ${since})` : ''}
              </AlertTitle>
              <Box component="ul" sx={{ m: 0, pl: 2 }}>
                {report.rules.map((r) => (
                  <li key={r.rule}>
                    <Typography variant="body2">
                      <strong>{r.title}</strong>: {r.detail}
                    </Typography>
                  </li>
                ))}
              </Box>
              {report.diagnosis.recommendation && (
                <Typography variant="body2" sx={{ mt: 1 }}>
                  <strong>Recommended:</strong> {report.diagnosis.recommendation}
                </Typography>
              )}
            </Alert>
          )}

          <Stack
            direction="row"
            sx={{
              justifyContent: 'space-between',
              alignItems: 'center',
              flexWrap: 'wrap',
              gap: 1,
            }}
          >
            <Button size="small" variant="outlined" onClick={runTroubleshoot}>
              Troubleshoot ATEM
            </Button>
            <FormControlLabel
              control={<Switch size="small" checked={desktopAlerts} onChange={(e) => void setDesktopAlerts(e.target.checked)} />}
              label={<Typography variant="body2">Desktop alerts</Typography>}
            />
          </Stack>

          {report?.mock && (
            <Box>
              <Typography variant="caption" color="text.secondary">
                Rehearse a fault (mock ATEM; start the stream first):
              </Typography>
              <Stack direction="row" spacing={1} sx={{ flexWrap: 'wrap', gap: 1, mt: 0.5 }}>
                {FAULTS.map((f) => (
                  <Button key={f.fault} size="small" onClick={() => void simulate(f.fault)}>
                    {f.label}
                  </Button>
                ))}
              </Stack>
            </Box>
          )}
        </Stack>
      </CardContent>

      <Dialog open={open} onClose={() => setOpen(false)} fullWidth maxWidth="sm">
        <DialogTitle>ATEM troubleshooting</DialogTitle>
        <DialogContent dividers>
          {running && (
            <Stack sx={{ alignItems: 'center', py: 3 }}>
              <CircularProgress size={28} />
            </Stack>
          )}
          {troubleshootError && <Alert severity="error">Troubleshoot failed: {troubleshootError}</Alert>}
          {troubleshoot && !running && <TroubleshootView result={troubleshoot} />}
        </DialogContent>
        <DialogActions>
          <Button onClick={runTroubleshoot} disabled={running}>
            Run again
          </Button>
          <Button onClick={() => setOpen(false)}>Close</Button>
        </DialogActions>
      </Dialog>
    </Card>
  )
}

const CHECK_CHIP = {
  pass: { color: 'success', label: 'pass' },
  warn: { color: 'warning', label: 'warn' },
  fail: { color: 'error', label: 'fail' },
  info: { color: 'default', label: 'info' },
} as const

function TroubleshootView({ result }: { result: TroubleshootResult }) {
  return (
    <Stack spacing={2}>
      <Box>
        <Typography variant="subtitle2" sx={{ mb: 1 }}>
          Next steps
        </Typography>
        <Box component="ol" sx={{ m: 0, pl: 2.5 }}>
          {result.next_steps.map((step) => (
            <li key={step}>
              <Typography variant="body2">{step}</Typography>
            </li>
          ))}
        </Box>
      </Box>
      <Box>
        <Typography variant="subtitle2" sx={{ mb: 1 }}>
          Checks
        </Typography>
        <Stack spacing={1}>
          {result.checks.map((c) => (
            <Stack key={c.id} direction="row" spacing={1} sx={{ alignItems: 'flex-start' }}>
              <Chip
                size="small"
                variant="outlined"
                color={CHECK_CHIP[c.status].color}
                label={CHECK_CHIP[c.status].label}
                sx={{ minWidth: 52 }}
              />
              <Box>
                <Typography variant="body2" sx={{ fontWeight: 600 }}>
                  {c.label}
                </Typography>
                <Typography variant="body2" color="text.secondary">
                  {c.detail}
                </Typography>
              </Box>
            </Stack>
          ))}
        </Stack>
      </Box>
    </Stack>
  )
}
