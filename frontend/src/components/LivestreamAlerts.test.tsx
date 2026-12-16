import { act, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { livestreamAPI, type LivestreamReport } from '@/api/livestream'
import { alertFor, headline, LivestreamHealthProvider } from '@/hooks/useLivestreamHealth'
import { LivestreamAlerts, cacheSummary } from './LivestreamAlerts'
import { cacheTone, LivestreamPanel } from './LivestreamPanel'

vi.mock('@/api/livestream', () => ({
  livestreamAPI: { diagnostics: vi.fn(), troubleshoot: vi.fn(), simulateFault: vi.fn() },
}))

const base: LivestreamReport = {
  enabled: true,
  running: true,
  mock: false,
  level: 'ok',
  level_since: null,
  cache_trend: { rate_per_second: null, seconds_to_full: null },
  unsupported: null,
  last_error: null,
  telemetry: {
    state: 'streaming',
    error: 'none',
    on_air: true,
    cache_used: 0.02,
    encoding_bitrate_bps: 4_000_000,
    duration_frames: 18000,
    timecode: '00:10:00:00',
    service_name: 'Restream.io',
    url_host: 'live.restream.io',
    key_configured: true,
  },
  rules: [],
  diagnosis: { code: 'HEALTHY', summary: 'Livestream healthy.', recommendation: '', confidence: 'high' },
  thresholds: { cache_warn: 0.5, cache_critical: 0.8 },
}

function make(overrides: Partial<LivestreamReport> = {}, telemetry: Partial<NonNullable<LivestreamReport['telemetry']>> = {}) {
  return { ...base, ...overrides, telemetry: { ...base.telemetry!, ...telemetry } } as LivestreamReport
}

const warning = make(
  {
    level: 'warning',
    cache_trend: { rate_per_second: 0.04, seconds_to_full: 19 },
    rules: [{ rule: 'ATEM-008', severity: 'warning', title: 'Stream cache filling', detail: 'full in about 19s' }],
    diagnosis: { code: 'STREAM_STALLING', summary: 'The cache is filling.', recommendation: 'Watch the timer.', confidence: 'low' },
  },
  { cache_used: 0.24 },
)

const critical = make(
  {
    level: 'critical',
    level_since: '2026-12-16T15:00:00Z',
    rules: [
      { rule: 'ATEM-002', severity: 'warning', title: 'Stream cache building', detail: 'x' },
      { rule: 'ATEM-004', severity: 'critical', title: 'Stream cache full', detail: 'The ATEM streaming cache is 100%.' },
    ],
    diagnosis: {
      code: 'ATEM_OUTBOUND_FAILURE',
      summary: "The ATEM's stream is not getting out.",
      recommendation: 'Stop the stream, then power-cycle the ATEM.',
      confidence: 'medium',
    },
  },
  { cache_used: 1 },
)

const diagnostics = vi.mocked(livestreamAPI.diagnostics)

// Node's built-in localStorage shadows jsdom's here; use an in-memory Storage.
function memoryStorage(): Storage {
  const data = new Map<string, string>()
  return {
    get length() {
      return data.size
    },
    clear: () => data.clear(),
    getItem: (key: string) => data.get(key) ?? null,
    key: (index: number) => Array.from(data.keys())[index] ?? null,
    removeItem: (key: string) => {
      data.delete(key)
    },
    setItem: (key: string, value: string) => {
      data.set(key, value)
    },
  }
}

function renderAlerts() {
  return render(
    <LivestreamHealthProvider intervalMs={20}>
      <LivestreamAlerts />
      <LivestreamPanel />
    </LivestreamHealthProvider>,
  )
}

beforeEach(() => {
  vi.mocked(livestreamAPI.diagnostics).mockReset()
  vi.mocked(livestreamAPI.troubleshoot).mockReset()
  vi.mocked(livestreamAPI.simulateFault).mockReset().mockResolvedValue(undefined)
  vi.stubGlobal('localStorage', memoryStorage())
  document.title = 'Church Production Director'
})

describe('alert rules', () => {
  it('announces rises, recoveries and easing', () => {
    expect(alertFor('ok', base)).toBeNull()
    expect(alertFor('ok', warning)?.kind).toBe('warning')
    expect(alertFor('warning', critical)?.kind).toBe('critical')
    expect(alertFor('critical', warning)?.kind).toBe('eased')
    expect(alertFor('critical', base)).toEqual({ kind: 'recovered', from: 'critical' })
  })

  it('headlines the most severe rule and summarises the cache', () => {
    expect(headline(critical)).toBe('Stream cache full')
    expect(cacheSummary(warning)).toBe('cache 24%, full in ~19s')
    expect(cacheSummary(critical)).toBe('cache 100%')
  })

  it('colors the meter by threshold or firing rule', () => {
    expect(cacheTone(base)).toBe('primary')
    expect(cacheTone(warning)).toBe('warning') // 24% but ETA rule firing
    expect(cacheTone(make({}, { cache_used: 0.85 }))).toBe('error')
  })
})

describe('LivestreamAlerts', () => {
  it('walks warning toast -> critical banner -> acknowledge -> recovered toast', async () => {
    diagnostics.mockResolvedValue(base)
    renderAlerts()
    await screen.findByText('HEALTHY')
    expect(screen.queryByTestId('livestream-toast')).not.toBeInTheDocument()

    diagnostics.mockResolvedValue(warning)
    const toast = await screen.findByTestId('livestream-toast')
    expect(toast).toHaveTextContent('Livestream warning: Stream cache filling')
    expect(toast).toHaveTextContent('Cache 24%, full in ~19s')
    await waitFor(() => expect(document.title).toBe('⚠ Stream warning · Church Production Director'))

    diagnostics.mockResolvedValue(critical)
    const banner = await screen.findByTestId('livestream-critical-banner')
    expect(banner).toHaveTextContent('Livestream critical: Stream cache full')
    expect(banner).toHaveTextContent('Do now: Stop the stream, then power-cycle the ATEM.')
    await waitFor(() => expect(screen.queryByTestId('livestream-toast')).not.toBeInTheDocument())
    expect(document.title).toBe('⛔ STREAM CRITICAL · Church Production Director')

    await userEvent.click(screen.getByRole('button', { name: 'Acknowledge' }))
    expect(screen.getByTestId('livestream-critical-banner')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Acknowledge' })).not.toBeInTheDocument()

    diagnostics.mockResolvedValue(base)
    expect(await screen.findByText('Livestream recovered.')).toBeInTheDocument()
    expect(screen.queryByTestId('livestream-critical-banner')).not.toBeInTheDocument()
    expect(document.title).toBe('Church Production Director')
  })

  it('sends a desktop notification for a critical fault when enabled and the tab is hidden', async () => {
    const created: { title: string; options: NotificationOptions }[] = []
    class FakeNotification {
      static permission = 'granted'
      static requestPermission = vi.fn().mockResolvedValue('granted')
      constructor(title: string, options: NotificationOptions) {
        created.push({ title, options })
      }
    }
    vi.stubGlobal('Notification', FakeNotification)
    Object.defineProperty(document, 'hidden', { configurable: true, get: () => true })
    localStorage.setItem('livestreamDesktopAlerts', 'on')
    try {
      diagnostics.mockResolvedValue(base)
      renderAlerts()
      await screen.findByText('HEALTHY')
      expect(screen.getByLabelText('Desktop alerts')).toBeChecked()
      diagnostics.mockResolvedValue(critical)
      await waitFor(() => expect(created).toHaveLength(1))
      expect(created[0].title).toBe('Livestream CRITICAL')
      expect(created[0].options.requireInteraction).toBe(true)
    } finally {
      Object.defineProperty(document, 'hidden', { configurable: true, get: () => false })
    }
  })
})

describe('LivestreamPanel', () => {
  it('shows stats, the cache meter with ETA, rules and the diagnosis', async () => {
    diagnostics.mockResolvedValue(warning)
    renderAlerts()
    expect(await screen.findByText('WARNING')).toBeInTheDocument()
    expect(screen.getByText('ON AIR')).toBeInTheDocument()
    expect(screen.getByText('00:10:00:00')).toBeInTheDocument()
    expect(screen.getByText('4.0 Mbps')).toBeInTheDocument()
    expect(screen.getByText('Filling · 24% · full in ~19s')).toBeInTheDocument()
    expect(screen.getByRole('progressbar', { name: 'Stream cache 24% (Filling)' })).toBeInTheDocument()
    expect(screen.getByTestId('livestream-diagnosis')).toHaveTextContent('Stream cache filling')
    expect(screen.queryByText(/Rehearse a fault/)).not.toBeInTheDocument()
  })

  it('flags a missing stream key and an old bridge', async () => {
    diagnostics.mockResolvedValue(make({ unsupported: 'rebuild atem-bridge' }, { key_configured: false, on_air: false, state: 'idle' }))
    renderAlerts()
    expect(await screen.findByText(/No stream key on the ATEM/)).toBeInTheDocument()
    expect(screen.getByText('rebuild atem-bridge')).toBeInTheDocument()
    expect(screen.getAllByText('OFF AIR').length).toBeGreaterThan(0)
  })

  it('runs the layered troubleshoot in a dialog', async () => {
    diagnostics.mockResolvedValue(base)
    vi.mocked(livestreamAPI.troubleshoot).mockResolvedValue({
      status: 'problem',
      mock: false,
      checks: [{ id: 'bridge', label: 'ATEM bridge', status: 'fail', detail: 'atem-bridge is not answering' }],
      next_steps: ['Start the ATEM bridge.'],
    })
    renderAlerts()
    await screen.findByText('HEALTHY')
    await userEvent.click(screen.getByRole('button', { name: 'Troubleshoot ATEM' }))
    expect(await screen.findByText('Start the ATEM bridge.')).toBeInTheDocument()
    expect(screen.getByText('atem-bridge is not answering')).toBeInTheDocument()
  })

  it('offers fault rehearsal only with the mock ATEM', async () => {
    diagnostics.mockResolvedValue(make({ mock: true }))
    renderAlerts()
    await userEvent.click(await screen.findByRole('button', { name: 'Stall (Dec incident)' }))
    expect(livestreamAPI.simulateFault).toHaveBeenCalledWith('outbound_blocked')
  })

  it('reports when health is unavailable', async () => {
    diagnostics.mockRejectedValue(new Error('HTTP 503'))
    renderAlerts()
    expect(await screen.findByText('Livestream health unavailable (HTTP 503).')).toBeInTheDocument()
  })
})

// Keep act() warnings from leaking between tests when polls resolve late.
afterEach(async () => {
  await act(async () => {})
})
