import { api, workspaceHeader } from '../api/client'
import type { components } from '../shared'
import { POLL_MS, polledRead, serverNow, type PolledState } from './polledRead'

// The sessions a person steers (docs/adr/0078), read once for every surface
// that shows them: the line on the tasks board and the sessions page. One
// store and one poll, for the reason the running-timer store gives at
// length: two copies of one fact disagree.
type Page = components['schemas']['SessionsPage']

export const SESSIONS_POLL_MS = POLL_MS

export type SessionsState = PolledState<Page>

const store = polledRead<Page>(async () => {
  const { data, error } = await api.GET('/sessions', {
    params: { header: workspaceHeader(), query: { limit: 200 } },
  })
  return error ? undefined : data
})

/** Read now, joining a read already on the wire. */
export const refreshSessions = store.refresh

/** The sessions page as last read, and a clock that moves every 30 s so
 * the durations on screen move with it. */
export const useSessions = store.use

/** The server's "now", advanced by what has elapsed here since the read. */
export const serverNowMs = serverNow<Page>

/** Test seam: forget what was read. Never call from app code. */
export const __resetSessions = store.reset
