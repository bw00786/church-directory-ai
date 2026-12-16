/**
 * Shared livestream health state: one 2 s poll of GET /atem/stream/diagnostics
 * feeds the critical banner, the warning/recovery toasts, the tab title,
 * optional desktop notifications and the Livestream panel.
 *
 * Visual alerts exist because operators may not wear the voice headset. No
 * sound is played: browser audio on the production PC can leak into the
 * stream or PA, the same routing risk the voice system guards against.
 */

import React, { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState } from 'react'

import { livestreamAPI, type LivestreamLevel, type LivestreamReport } from '@/api/livestream'

export type AlertEvent =
  | { kind: 'warning'; report: LivestreamReport }
  | { kind: 'critical'; report: LivestreamReport }
  | { kind: 'recovered'; from: LivestreamLevel }
  | { kind: 'eased'; report: LivestreamReport } // critical -> warning

const RANK: Record<LivestreamLevel, number> = {
  ok: 0,
  warning: 1,
  critical: 2,
}

/** Pure transition rule: what (if anything) to announce when the level changes. */
export function alertFor(previous: LivestreamLevel, report: LivestreamReport): AlertEvent | null {
  const level = report.level
  if (level === previous) return null
  if (RANK[level] > RANK[previous]) return level === 'critical' ? { kind: 'critical', report } : { kind: 'warning', report }
  if (level === 'ok') return { kind: 'recovered', from: previous }
  return { kind: 'eased', report }
}

/** One-line headline for an alert: the most severe firing rule, else the diagnosis. */
export function headline(report: LivestreamReport): string {
  const top = report.rules.find((r) => r.severity === 'critical') ?? report.rules[0]
  return top?.title ?? report.diagnosis.summary ?? 'Livestream problem'
}

const DESKTOP_PREF_KEY = 'livestreamDesktopAlerts'
const TITLE_PREFIX: Record<LivestreamLevel, string> = {
  ok: '',
  warning: '⚠ Stream warning · ',
  critical: '⛔ STREAM CRITICAL · ',
}

interface LivestreamHealthValue {
  report: LivestreamReport | null
  error: string | null
  /** Latest alert transition, for toasts. Increments `alertId` each time. */
  alert: AlertEvent | null
  alertId: number
  bannerAcknowledged: boolean
  acknowledgeBanner: () => void
  desktopAlerts: boolean
  setDesktopAlerts: (on: boolean) => Promise<void>
  refresh: () => Promise<void>
}

const LivestreamHealthContext = createContext<LivestreamHealthValue | null>(null)

function desktopSupported(): boolean {
  return typeof window !== 'undefined' && 'Notification' in window
}

function notifyDesktop(event: AlertEvent) {
  if (!desktopSupported() || Notification.permission !== 'granted') return
  if (typeof document !== 'undefined' && !document.hidden) return // the page already shows it
  if (event.kind !== 'warning' && event.kind !== 'critical') return
  const critical = event.kind === 'critical'
  new Notification(critical ? 'Livestream CRITICAL' : 'Livestream warning', {
    body: `${headline(event.report)}. ${event.report.diagnosis.summary}`,
    tag: 'livestream-health',
    requireInteraction: critical,
  })
}

export function LivestreamHealthProvider({ children, intervalMs = 2000 }: { children: React.ReactNode; intervalMs?: number }) {
  const [report, setReport] = useState<LivestreamReport | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [alert, setAlert] = useState<AlertEvent | null>(null)
  const [alertId, setAlertId] = useState(0)
  const [bannerAcknowledged, setBannerAcknowledged] = useState(false)
  const [desktopAlerts, setDesktopPref] = useState<boolean>(() => {
    try {
      return localStorage.getItem(DESKTOP_PREF_KEY) === 'on'
    } catch {
      return false
    }
  })
  const previous = useRef<LivestreamLevel>('ok')
  const desktopRef = useRef(desktopAlerts)
  desktopRef.current = desktopAlerts
  const baseTitle = useRef<string>(typeof document !== 'undefined' ? document.title : '')

  const refresh = useCallback(async () => {
    try {
      const next = await livestreamAPI.diagnostics()
      setReport(next)
      setError(null)
      const event = alertFor(previous.current, next)
      previous.current = next.level
      if (event) {
        if (event.kind === 'critical') setBannerAcknowledged(false)
        setAlert(event)
        setAlertId((n) => n + 1)
        if (desktopRef.current) notifyDesktop(event)
      }
    } catch (e) {
      setError(e instanceof Error ? e.message : 'unavailable')
    }
  }, [])

  useEffect(() => {
    let cancelled = false
    let running = false
    const tick = async () => {
      if (running || cancelled) return
      running = true
      try {
        await refresh()
      } finally {
        running = false
      }
    }
    tick()
    const id = setInterval(tick, intervalMs)
    return () => {
      cancelled = true
      clearInterval(id)
    }
  }, [refresh, intervalMs])

  // The tab title stays visible when EasyWorship or another window is on top.
  const level = report?.level ?? 'ok'
  useEffect(() => {
    document.title = TITLE_PREFIX[level] + baseTitle.current
  }, [level])
  useEffect(
    () => () => {
      document.title = baseTitle.current
    },
    [],
  )

  const setDesktopAlerts = useCallback(async (on: boolean) => {
    let enabled = on
    if (on && desktopSupported() && Notification.permission !== 'granted') {
      enabled = (await Notification.requestPermission()) === 'granted'
    }
    if (on && !desktopSupported()) enabled = false
    setDesktopPref(enabled)
    try {
      localStorage.setItem(DESKTOP_PREF_KEY, enabled ? 'on' : 'off')
    } catch {
      // Private mode: preference just won't persist.
    }
  }, [])

  const value = useMemo<LivestreamHealthValue>(
    () => ({
      report,
      error,
      alert,
      alertId,
      bannerAcknowledged,
      acknowledgeBanner: () => setBannerAcknowledged(true),
      desktopAlerts,
      setDesktopAlerts,
      refresh,
    }),
    [report, error, alert, alertId, bannerAcknowledged, desktopAlerts, setDesktopAlerts, refresh],
  )
  return <LivestreamHealthContext.Provider value={value}>{children}</LivestreamHealthContext.Provider>
}

export function useLivestreamHealth(): LivestreamHealthValue {
  const value = useContext(LivestreamHealthContext)
  if (!value) throw new Error('useLivestreamHealth must be used inside LivestreamHealthProvider')
  return value
}
