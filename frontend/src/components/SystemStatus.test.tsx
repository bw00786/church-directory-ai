import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { apiFetch } from '@/api/client'
import { useHealth } from '@/hooks/useHealth'
import { SystemStatus } from './SystemStatus'

vi.mock('@/api/client', () => ({ apiFetch: vi.fn() }))
vi.mock('@/hooks/useHealth', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/hooks/useHealth')>()),
  useHealth: vi.fn(),
}))

const json = (body: unknown, ok = true, status = 200) =>
  ({ ok, status, json: async () => body }) as Response

describe('SystemStatus', () => {
  beforeEach(() => {
    vi.mocked(apiFetch).mockReset()
    vi.mocked(useHealth).mockReturnValue({
      backendDown: false,
      loading: false,
      ready: {
        status: 'degraded',
        components: { livestream: { status: 'degraded', detail: 'no stream key configured on the ATEM' } },
        checks: {},
      },
    })
  })

  it('labels the livestream row', () => {
    render(<SystemStatus />)
    expect(screen.getByText('Livestream')).toBeInTheDocument()
  })

  it('runs the pre-service stream check and lists each result', async () => {
    vi.mocked(apiFetch).mockResolvedValue(
      json({
        status: 'fail',
        checks: [
          { id: 'stream_key', label: 'Stream key', status: 'fail', detail: 'The stream key is empty.' },
          { id: 'dns', label: 'Internet name lookup', status: 'pass', detail: 'ok' },
        ],
      }),
    )
    render(<SystemStatus />)
    await userEvent.click(screen.getByRole('button', { name: 'Check' }))
    expect(apiFetch).toHaveBeenCalledWith('/atem/stream/preflight', { method: 'POST' })
    expect(await screen.findByText(/Stream key/)).toBeInTheDocument()
    expect(screen.getByText(/Internet name lookup/)).toBeInTheDocument()
    expect(screen.getAllByText('fail').length).toBeGreaterThanOrEqual(2)
  })

  it('shows an error when the check cannot run', async () => {
    vi.mocked(apiFetch).mockResolvedValue(json({}, false, 503))
    render(<SystemStatus />)
    await userEvent.click(screen.getByRole('button', { name: 'Check' }))
    expect(await screen.findByText('HTTP 503')).toBeInTheDocument()
  })
})
