/**
 * Livestream health API (backend docs/livestream-health.md).
 * GET /atem/stream/diagnostics is cheap (cached monitor state) and safe to poll.
 */

import { apiFetch } from './client'

export type LivestreamLevel = 'ok' | 'warning' | 'critical'

export interface LivestreamTelemetry {
  state: string
  error: string
  on_air: boolean
  cache_used: number // 0-1
  encoding_bitrate_bps: number
  duration_frames: number
  timecode: string
  service_name: string
  url_host: string
  key_configured: boolean
}

export interface LivestreamRule {
  rule: string
  severity: 'warning' | 'critical'
  title: string
  detail: string
}

export interface LivestreamReport {
  enabled: boolean
  running: boolean
  mock: boolean
  level: LivestreamLevel
  level_since: string | null
  cache_trend: {
    rate_per_second: number | null
    seconds_to_full: number | null
  }
  unsupported: string | null
  last_error: string | null
  telemetry: LivestreamTelemetry | null
  rules: LivestreamRule[]
  diagnosis: {
    code: string
    summary: string
    recommendation: string
    confidence: string
  }
  thresholds: {
    cache_warn: number
    cache_critical: number
    [key: string]: number
  }
}

export interface TroubleshootCheck {
  id: string
  label: string
  status: 'pass' | 'warn' | 'fail' | 'info'
  detail: string
}

export interface TroubleshootResult {
  status: 'ok' | 'attention' | 'problem'
  mock: boolean
  checks: TroubleshootCheck[]
  next_steps: string[]
}

export type StreamFault = 'none' | 'outbound_blocked' | 'slow_upload' | 'key_missing'

async function json<T>(res: Response): Promise<T> {
  if (!res.ok) throw new Error(`HTTP ${res.status}`)
  return (await res.json()) as T
}

export const livestreamAPI = {
  async diagnostics(): Promise<LivestreamReport> {
    return json(await apiFetch('/atem/stream/diagnostics'))
  },
  async troubleshoot(): Promise<TroubleshootResult> {
    return json(await apiFetch('/atem/troubleshoot'))
  },
  /** Mock ATEM only: rehearse a fault so operators can see the alerts. */
  async simulateFault(fault: StreamFault): Promise<void> {
    await json(
      await apiFetch('/atem/stream/simulate-fault', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ fault }),
      }),
    )
  },
}
