import { useEffect, useSyncExternalStore } from 'react'
import type { Middleware } from 'openapi-fetch'
import { api } from '../api/client'
import type { paths } from '../shared'
import { lookupsWatched, onWatchedChange, tasksMoved } from '../lib/prefixLookup'
import { useChangeWatch, watermarkProbe } from '../lib/useChangeWatch'

const probe = watermarkProbe('tasks')

// What changes the state or the shelf a chip shows. Typed against the API
// description, so a path that stops existing fails the build. A move made some
// other way in this tab shows at the next poll, like one made elsewhere.
const MOVES: ReadonlySet<string> = new Set<keyof paths>([
  '/tasks/{task_id}/state',
  '/tasks/{task_id}/archive',
  '/tasks/{task_id}/unarchive',
  '/tasks/{task_id}/delete',
  '/tasks/{task_id}/restore',
  '/tasks/decisions/close',
])

const ownMoves: Middleware = {
  onResponse({ request, response, schemaPath }) {
    if (request.method === 'POST' && response.ok && MOVES.has(schemaPath)) tasksMoved()
    return undefined
  },
}

/**
 * Tells the lookups on screen when the tasks of the workspace have changed
 * (lib/prefixLookup.ts): at once for a move made in this tab, at the next poll
 * of the tasks counter for one made anywhere else. The counter is polled only
 * while something shows a lookup, so a page with no reference costs nothing.
 */
export function LookupWatch({ workspaceId }: { workspaceId: string }) {
  const watched = useSyncExternalStore(onWatchedChange, lookupsWatched)
  useChangeWatch({ enabled: watched, resetKey: workspaceId, probe, onChange: tasksMoved })
  useEffect(() => {
    api.use(ownMoves)
    return () => api.eject(ownMoves)
  }, [])
  return null
}
