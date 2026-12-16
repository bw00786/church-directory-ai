/**
 * Page-level livestream alerts, independent of the voice headset:
 *
 * - Critical: a red banner pinned to the top of the page until the stream
 *   recovers. "Acknowledge" collapses it to one line; it never disappears
 *   while the fault is active.
 * - Warning: an amber toast that stays until dismissed or the level changes.
 * - Recovered: a green toast that hides itself after 6 s.
 */

import React, { useEffect, useState } from 'react'
import Alert from '@mui/material/Alert'
import AlertTitle from '@mui/material/AlertTitle'
import Box from '@mui/material/Box'
import Button from '@mui/material/Button'
import Snackbar from '@mui/material/Snackbar'

import { headline, useLivestreamHealth, type AlertEvent } from '@/hooks/useLivestreamHealth'
import type { LivestreamReport } from '@/api/livestream'

export function cacheSummary(report: LivestreamReport): string {
  const t = report.telemetry
  if (!t) return ''
  const pct = `cache ${Math.round(t.cache_used * 100)}%`
  const eta = report.cache_trend?.seconds_to_full
  return eta != null && t.cache_used < 1 ? `${pct}, full in ~${Math.round(eta)}s` : pct
}

function scrollToPanel() {
  document.getElementById('livestream-panel')?.scrollIntoView({ behavior: 'smooth', block: 'start' })
}

export function LivestreamAlerts() {
  const { report, alert, alertId, bannerAcknowledged, acknowledgeBanner } = useLivestreamHealth()
  const [toast, setToast] = useState<AlertEvent | null>(null)

  useEffect(() => {
    if (!alert) return
    // Critical gets the banner; the toast slot shows warnings and recoveries.
    setToast(alert.kind === 'critical' ? null : alert)
  }, [alert, alertId])

  const critical = report?.level === 'critical'

  return (
    <>
      {critical && report && (
        <Box
          sx={{
            position: 'sticky',
            top: 0,
            zIndex: (theme) => theme.zIndex.appBar + 1,
          }}
        >
          <Alert
            severity="error"
            variant="filled"
            square
            data-testid="livestream-critical-banner"
            action={
              <Box sx={{ display: 'flex', gap: 1 }}>
                <Button color="inherit" size="small" onClick={scrollToPanel}>
                  Details
                </Button>
                {!bannerAcknowledged && (
                  <Button color="inherit" size="small" variant="outlined" onClick={acknowledgeBanner}>
                    Acknowledge
                  </Button>
                )}
              </Box>
            }
          >
            {bannerAcknowledged ? (
              <>
                <strong>Livestream critical:</strong> {headline(report)} ({cacheSummary(report)})
              </>
            ) : (
              <>
                <AlertTitle>Livestream critical: {headline(report)}</AlertTitle>
                {report.diagnosis.summary} {cacheSummary(report) && `(${cacheSummary(report)}.)`}
                {report.diagnosis.recommendation && (
                  <Box component="div" sx={{ mt: 0.5 }}>
                    <strong>Do now:</strong> {report.diagnosis.recommendation}
                  </Box>
                )}
              </>
            )}
          </Alert>
        </Box>
      )}

      <Snackbar
        open={toast !== null && !critical}
        anchorOrigin={{ vertical: 'top', horizontal: 'center' }}
        autoHideDuration={toast?.kind === 'recovered' ? 6000 : null}
        onClose={(_, reason) => {
          if (reason !== 'clickaway') setToast(null)
        }}
      >
        <div>{toast && <ToastBody event={toast} report={report} onClose={() => setToast(null)} />}</div>
      </Snackbar>
    </>
  )
}

function ToastBody({ event, report, onClose }: { event: AlertEvent; report: LivestreamReport | null; onClose: () => void }) {
  if (event.kind === 'recovered') {
    return (
      <Alert severity="success" variant="filled" onClose={onClose} data-testid="livestream-toast">
        Livestream recovered.
      </Alert>
    )
  }
  const current = report ?? ('report' in event ? event.report : null)
  if (!current) return null
  return (
    <Alert
      severity="warning"
      variant="filled"
      onClose={onClose}
      data-testid="livestream-toast"
      action={
        <Button color="inherit" size="small" onClick={scrollToPanel}>
          Details
        </Button>
      }
    >
      <AlertTitle>Livestream warning: {headline(current)}</AlertTitle>
      {cacheSummary(current) && `${cacheSummary(current).replace(/^c/, 'C')}. `}
      {current.diagnosis.summary}
    </Alert>
  )
}
