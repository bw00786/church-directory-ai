import React, { useCallback, useState } from 'react'
import Alert from '@mui/material/Alert'
import Button from '@mui/material/Button'
import Card from '@mui/material/Card'
import CardContent from '@mui/material/CardContent'
import CardHeader from '@mui/material/CardHeader'
import Chip from '@mui/material/Chip'
import Stack from '@mui/material/Stack'
import Tooltip from '@mui/material/Tooltip'
import Typography from '@mui/material/Typography'
import MonitorHeartIcon from '@mui/icons-material/MonitorHeart'

import { apiFetch } from '@/api/client'
import {
  COMPONENT_LABELS,
  type CapabilityState,
  type ComponentStatus,
  type PreflightStatus,
  type ReadyResponse,
  useHealth,
} from '@/hooks/useHealth'

type ChipColor = 'success' | 'warning' | 'error' | 'default' | 'info'

const COLOR: Record<ComponentStatus | 'unknown', ChipColor> = {
  ok: 'success',
  mock: 'info',
  off: 'default',
  degraded: 'warning',
  down: 'error',
  unknown: 'default',
}

// Switched off, working against a mock, limping and broken each get their
// own colour and their own word: none of them is shown as plain "working".
const CAPABILITY_COLOR: Record<CapabilityState, ChipColor> = {
  available: 'success',
  mock: 'info',
  disabled: 'default',
  degraded: 'warning',
  unavailable: 'error',
}

interface PreflightCheck {
  id: string
  group?: string
  label: string
  status: PreflightStatus
  detail: string
  required?: boolean
}

interface PreflightResponse {
  status: PreflightStatus
  checks: PreflightCheck[]
  nothing_changed?: string[]
}

const PREFLIGHT_COLOR: Record<PreflightStatus, ChipColor> = {
  pass: 'success',
  warn: 'warning',
  fail: 'error',
  skip: 'default',
}

const label = (key: string) => COMPONENT_LABELS[key] ?? key

interface OllamaResponse {
  ok?: boolean
  model?: string
  base_url?: string
  error?: string
}

/**
 * Why the system is not ready, which components are mocks, and what the room
 * can do. Renders nothing for an answer that carries none of these (an older
 * backend, or no answer yet).
 */
function ReadinessSummary({ ready }: { ready: ReadyResponse | null }) {
  const blocking = ready?.blocking ?? []
  const mocked = ready?.mock ?? []
  const capabilities = Object.entries(ready?.capabilities ?? {})
  return (
    <>
      {blocking.length > 0 && (
        <Alert severity="error" sx={{ py: 0 }}>
          Not ready: {blocking.map((b) => `${label(b.component)} ${b.reason}`).join('; ')}
        </Alert>
      )}
      {mocked.length > 0 && (
        <Alert severity="info" sx={{ py: 0 }}>
          Mock in use, not the real equipment: {mocked.map(label).join(', ')}
        </Alert>
      )}
      {capabilities.length > 0 && <Typography variant="overline">What the room can do</Typography>}
      {capabilities.map(([key, c]) => (
        <Row key={key} label={c.label} level={CAPABILITY_COLOR[c.state] ?? 'default'} text={c.state} tooltip={c.detail || undefined} />
      ))}
      {capabilities.length > 0 && <Typography variant="overline">Components</Typography>}
    </>
  )
}

/**
 * Pre-service checklist from GET /health/ready: what the room can do, then
 * one row per backend component (database, ATEM, cameras, EasyWorship, mixer,
 * audio, Ollama, AI Director, slide verification, voice, livestream), plus an
 * on-demand Ollama inference test and the whole-system pre-service check
 * (GET /system/preflight). Everything here is a read: no button on this panel
 * moves a camera, cuts, starts or stops the stream, or changes the mixer.
 */
export function SystemStatus() {
  const { ready, backendDown } = useHealth()
  const [ollama, setOllama] = useState<{ level: ChipColor; text: string }>({
    level: 'default',
    text: 'not tested',
  })
  const [testing, setTesting] = useState(false)
  const [preflight, setPreflight] = useState<PreflightResponse | null>(null)
  const [preflightError, setPreflightError] = useState<string | null>(null)
  const [checking, setChecking] = useState(false)

  // Whole-system pre-service check: camera route and frames, PTZ, ATEM session,
  // mixer and audio device, EasyWorship, database, model, and the livestream path.
  const runPreflight = useCallback(async () => {
    setChecking(true)
    setPreflightError(null)
    try {
      const res = await apiFetch('/system/preflight')
      if (!res.ok) throw new Error(`HTTP ${res.status}`)
      setPreflight((await res.json()) as PreflightResponse)
    } catch (e) {
      setPreflight(null)
      setPreflightError(e instanceof Error ? e.message : 'failed')
    } finally {
      setChecking(false)
    }
  }, [])

  // On-demand only: runs a real (short) inference on the configured Ollama.
  const testOllama = useCallback(async () => {
    setTesting(true)
    try {
      const res = await apiFetch('/health/ollama')
      const body = (await res.json()) as OllamaResponse
      const good = res.ok && body.ok !== false && !body.error
      const where = body.base_url ? ` @ ${body.base_url}` : ''
      setOllama({
        level: good ? 'success' : 'error',
        text: good ? `${body.model ?? 'model'} responding${where}` : `${body.error ?? 'failed'}${where}`,
      })
    } catch {
      setOllama({ level: 'error', text: 'unreachable' })
    } finally {
      setTesting(false)
    }
  }, [])

  const components = ready?.components ?? {}
  const order = Object.keys(COMPONENT_LABELS).filter((k) => k in components)
  const extra = Object.keys(components).filter((k) => !(k in COMPONENT_LABELS))

  return (
    <Card>
      <CardHeader
        avatar={<MonitorHeartIcon color="primary" />}
        title="System Status"
        subheader={backendDown ? 'Backend offline' : ready ? `${ready.status}${ready.version ? ` · v${ready.version}` : ''}` : 'checking…'}
        titleTypographyProps={{ variant: 'subtitle2' }}
      />
      <CardContent>
        <Stack spacing={1}>
          <ReadinessSummary ready={ready} />
          <Row label="Backend API" level={backendDown ? 'error' : ready ? 'success' : 'default'} text={backendDown ? 'offline' : ready ? 'online' : 'checking'} />
          {[...order, ...extra].map((key) => {
            const c = components[key]
            const name = c.required === false ? `${label(key)} (optional)` : label(key)
            return <Row key={key} label={name} level={COLOR[c.status] ?? 'default'} text={c.status} tooltip={c.detail} />
          })}
          <Row
            label="Ollama inference"
            level={ollama.level}
            text={ollama.text}
            action={
              <Button size="small" onClick={testOllama} disabled={testing || backendDown}>
                {testing ? 'Testing...' : 'Test'}
              </Button>
            }
          />
          <Row
            label="Pre-service check (changes nothing)"
            level={preflightError ? 'error' : preflight ? PREFLIGHT_COLOR[preflight.status] : 'default'}
            text={preflightError ?? preflight?.status ?? 'not run'}
            action={
              <Button size="small" onClick={runPreflight} disabled={checking || backendDown}>
                {checking ? 'Checking...' : 'Check'}
              </Button>
            }
          />
          {preflight?.checks.map((c) => (
            <Row
              key={c.id}
              label={`  ${c.label}${c.required === false ? ' (optional)' : ''}`}
              level={PREFLIGHT_COLOR[c.status] ?? 'default'}
              text={c.status}
              tooltip={c.detail}
            />
          ))}
        </Stack>
      </CardContent>
    </Card>
  )
}

function Row({ label, level, text, tooltip, action }: { label: string; level: ChipColor; text: string; tooltip?: string; action?: React.ReactNode }) {
  const chip = <Chip size="small" variant="outlined" color={level} label={text} />
  return (
    <Stack direction="row" sx={{ alignItems: 'center', justifyContent: 'space-between' }}>
      <Typography variant="body2">{label}</Typography>
      <Stack direction="row" spacing={1} sx={{ alignItems: 'center' }}>
        {action}
        {tooltip ? <Tooltip title={tooltip}>{chip}</Tooltip> : chip}
      </Stack>
    </Stack>
  )
}
