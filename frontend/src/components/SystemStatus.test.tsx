import { render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { apiFetch } from '@/api/client'
import { type ReadyResponse, useHealth } from '@/hooks/useHealth'
// A real backend answer: backend/tests/test_ops_integration.py (I03) rebuilds
// this file from its own rows and fails if the two disagree.
import readyFixture from '@/test/fixtures/health-ready.json'
import { SystemStatus } from './SystemStatus'

vi.mock('@/api/client', () => ({ apiFetch: vi.fn() }))
vi.mock('@/hooks/useHealth', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/hooks/useHealth')>()),
  useHealth: vi.fn(),
}))

const json = (body: unknown, ok = true, status = 200) =>
  ({ ok, status, json: async () => body }) as Response

const ready = readyFixture as unknown as ReadyResponse

/** The chip text shown on the row whose label is `label`. */
const chipOf = (label: string) => {
  const row = screen.getByText(label).parentElement as HTMLElement
  return within(row).getByText(/^[a-z_]+$/).textContent
}

describe('SystemStatus', () => {
  beforeEach(() => {
    vi.mocked(apiFetch).mockReset()
    vi.mocked(useHealth).mockReturnValue({ backendDown: false, loading: false, ready })
  })

  it('labels every component the backend reports', () => {
    render(<SystemStatus />)
    expect(screen.getByText('Livestream (optional)')).toBeInTheDocument()
    for (const key of Object.keys(ready.components)) {
      expect(screen.queryByText(new RegExp(`^${key}( \\(optional\\))?$`))).toBeNull()
    }
  })

  it('shows each backend status under its own word', () => {
    render(<SystemStatus />)
    expect(chipOf('Database (optional)')).toBe('ok')
    expect(chipOf('Production memory (optional)')).toBe('degraded')
    expect(chipOf('ATEM switcher')).toBe('down')
    expect(chipOf('Livestream (optional)')).toBe('off')
    expect(chipOf('Mixer meters')).toBe('mock')
  })

  it('says what the room can do, with switched off and broken told apart', () => {
    render(<SystemStatus />)
    expect(screen.getByText('What the room can do')).toBeInTheDocument()
    expect(chipOf('Manual control from the app')).toBe('unavailable')
    expect(chipOf('Vision-based framing')).toBe('available')
    expect(chipOf('Audio-driven cues')).toBe('mock')
    expect(chipOf('Stream telemetry')).toBe('disabled')
    expect(chipOf('Production memory')).toBe('degraded')
  })

  it('says why it is not ready and that a mock is not the real equipment', () => {
    render(<SystemStatus />)
    expect(
      screen.getByText('Not ready: ATEM switcher down; Mixer meters required, but running as a mock'),
    ).toBeInTheDocument()
    expect(screen.getByText('Mock in use, not the real equipment: Mixer meters')).toBeInTheDocument()
  })

  it('marks what the rig does not require', () => {
    render(<SystemStatus />)
    expect(screen.getByText('Camera vision (optional)')).toBeInTheDocument()
    expect(screen.getByText('ATEM switcher')).toBeInTheDocument()
    expect(screen.queryByText('ATEM switcher (optional)')).toBeNull()
  })

  it('still renders an answer from an older backend', () => {
    vi.mocked(useHealth).mockReturnValue({
      backendDown: false,
      loading: false,
      ready: {
        status: 'degraded',
        components: { livestream: { status: 'degraded', detail: 'no stream key configured on the ATEM' } },
        checks: {},
      },
    })
    render(<SystemStatus />)
    expect(chipOf('Livestream')).toBe('degraded')
    expect(screen.queryByText('What the room can do')).toBeNull()
  })

  it('runs the pre-service check as a read and lists each result', async () => {
    vi.mocked(apiFetch).mockResolvedValue(
      json({
        status: 'fail',
        read_only: true,
        checks: [
          { id: 'atem_session', group: 'atem', label: 'ATEM switcher session', status: 'fail', detail: 'not connected', required: true },
          { id: 'frames_camera_1', group: 'vision', label: 'Camera frames: camera_1', status: 'pass', detail: '640x360', required: false },
          { id: 'audio_device', group: 'audio', label: 'USB audio device', status: 'skip', detail: 'switched off', required: false },
          { id: 'stream_stream_key', group: 'livestream', label: 'Stream key', status: 'warn', detail: 'off air', required: false },
        ],
      }),
    )
    render(<SystemStatus />)
    await userEvent.click(screen.getByRole('button', { name: 'Check' }))
    expect(apiFetch).toHaveBeenCalledTimes(1)
    expect(apiFetch).toHaveBeenCalledWith('/system/preflight')
    expect(await screen.findByText(/ATEM switcher session/)).toBeInTheDocument()
    expect(screen.getByText(/Camera frames: camera_1 \(optional\)/)).toBeInTheDocument()
    expect(screen.getByText(/USB audio device \(optional\)/)).toBeInTheDocument()
    expect(screen.getAllByText('fail').length).toBeGreaterThanOrEqual(2)
    expect(screen.getByText('skip')).toBeInTheDocument()
    expect(screen.getByText('warn')).toBeInTheDocument()
  })

  it('shows an error when the check cannot run', async () => {
    vi.mocked(apiFetch).mockResolvedValue(json({}, false, 503))
    render(<SystemStatus />)
    await userEvent.click(screen.getByRole('button', { name: 'Check' }))
    expect(await screen.findByText('HTTP 503')).toBeInTheDocument()
  })
})
