import { useCallback, useEffect, useState } from 'react'
import { api, workspaceHeader } from '../api/client'
import type { SessionMessage } from './sessionView'

// The person's messages to their sessions (docs/adr/0079), keyed by session.
// Read with every refresh of the sessions, and again after a send: a second
// clock would only disagree with the first.
export type Inbox = { bySession: Map<string, SessionMessage[]>; reload: () => void }

export function useInbox(wanted: boolean, tick: number): Inbox {
  const [bySession, setBySession] = useState<Map<string, SessionMessage[]>>(new Map())
  const [nudge, setNudge] = useState(0)
  useEffect(() => {
    if (!wanted) return
    let live = true
    void api
      .GET('/sessions/messages', { params: { header: workspaceHeader() } })
      .then(({ data }) => {
        if (!live || data === undefined) return
        const next = new Map<string, SessionMessage[]>()
        for (const m of data.messages) next.set(m.session_id, [...(next.get(m.session_id) ?? []), m])
        setBySession(next)
      })
    return () => {
      live = false
    }
  }, [wanted, tick, nudge])
  const reload = useCallback(() => setNudge((n) => n + 1), [])
  return { bySession, reload }
}
