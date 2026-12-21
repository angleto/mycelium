import { useEffect, useState, useSyncExternalStore } from 'react'
import { getSession } from '../auth/session'
import { clearOnWorkspaceChange } from './tenantCache'

// One server read shared by every surface that shows it, polled while
// something is showing it. The sessions store was the first of these; Oggi
// is the second, and the top-bar badge reads it, so the badge and the page
// it sends you to cannot disagree: they are one read.
//
// Polled, not pushed. There is no push channel in the app, and what these
// reads answer moves at a 15-second grain: a permission prompt is only
// reported by the host after it has waited about six seconds.

export const POLL_MS = 15000

export type PolledState<T extends { now: string }> = {
  /** False until a read has SUCCEEDED in the current workspace, so "nothing
   * waits" is never shown for "not read yet". */
  known: boolean
  page: T | null
  /** ``Date.now()`` when ``page`` arrived. Every "since" on screen is
   * measured on the server's clock (``page.now``) plus the time elapsed
   * here since then, so a laptop whose clock is off still reads right. */
  receivedAtMs: number
  /** The last read failed. What was read before stays on screen, and says
   * how old it is, rather than turning into an empty list. */
  failed: boolean
}

export type PolledRead<T extends { now: string }> = {
  use: () => PolledState<T> & { nowMs: number }
  refresh: () => Promise<void>
  /** Test seam: forget what was read. Never call from app code. */
  reset: () => void
}

/** A store over ``fetch``, which answers the page or ``undefined`` when
 * the read failed. */
export function polledRead<T extends { now: string }>(
  fetch: () => Promise<T | undefined>,
): PolledRead<T> {
  const unknown: PolledState<T> = { known: false, page: null, receivedAtMs: 0, failed: false }
  let state = unknown
  let inflight: Promise<void> | null = null
  let listening = false
  const subs = new Set<() => void>()

  const publish = (next: PolledState<T>) => {
    state = next
    for (const s of subs) s()
  }
  const workspace = () => getSession()?.workspaceId ?? null

  // A switch drops what was read in the other workspace, and reads again
  // only if something is showing it: a read nobody asked for is one that can
  // land after the next switch.
  clearOnWorkspaceChange(() => {
    publish(unknown)
    if (subs.size > 0) void refresh()
  })

  async function read(): Promise<void> {
    const ws = workspace()
    if (ws === null) return
    try {
      const data = await fetch()
      if (workspace() !== ws) return
      if (data === undefined) {
        publish({ ...state, failed: true })
        return
      }
      publish({ known: true, page: data, receivedAtMs: Date.now(), failed: false })
    } catch {
      if (workspace() === ws) publish({ ...state, failed: true })
    }
  }

  function refresh(): Promise<void> {
    if (inflight) return inflight
    const p = read().finally(() => {
      if (inflight === p) inflight = null
    })
    inflight = p
    return p
  }

  function listen(): void {
    if (listening) return
    listening = true
    const wake = () => {
      // Nobody is looking at a hidden tab, and the browser throttles its
      // timers anyway: the read waits for the tab to come back.
      if (document.visibilityState === 'visible' && subs.size > 0) void refresh()
    }
    document.addEventListener('visibilitychange', wake)
    window.addEventListener('focus', wake)
    window.addEventListener('online', wake)
    window.setInterval(wake, POLL_MS)
  }

  function subscribe(cb: () => void): () => void {
    subs.add(cb)
    return () => {
      subs.delete(cb)
    }
  }

  function use(): PolledState<T> & { nowMs: number } {
    const snap = useSyncExternalStore(subscribe, () => state, () => unknown)
    const [nowMs, setNowMs] = useState(() => Date.now())
    useEffect(() => {
      listen()
      void refresh()
      const clock = window.setInterval(() => setNowMs(Date.now()), 30000)
      return () => clearInterval(clock)
    }, [])
    return { ...snap, nowMs }
  }

  return {
    use,
    refresh,
    reset: () => {
      state = unknown
      inflight = null
    },
  }
}

/** The server's "now", advanced by what has elapsed here since the read. */
export function serverNow<T extends { now: string }>(s: PolledState<T>, nowMs: number): number {
  if (!s.page) return nowMs
  return new Date(s.page.now).getTime() + Math.max(0, nowMs - s.receivedAtMs)
}
