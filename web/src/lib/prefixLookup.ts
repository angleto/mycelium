// The SPA's cache and transport for ``GET /lookup/{prefix}``.
//
// What a code IS, which perimeter a caller is asking in, and how the
// request is built live in web/src/shared/prefix.ts, because the
// extension resolves the same codes against the same endpoint. What
// lives here is what only the SPA has: an in-process cache and the
// tenant-change invalidation that keeps it honest.
//
// Module-level, so the prefix that occurs N times in one rendered
// document collapses to one round trip. We intentionally do NOT
// coalesce via React state: the renderer mounts components
// synchronously, so concurrent calls all see ``inflight`` and await the
// same promise without spurious traffic.
//
// An answer carries the state of a task, which moves while the page is open,
// so having one is not a reason to serve it again. It is served without asking
// only while someone watches (``watchLookups``: a chip on screen, an editor
// with references), because then the tasks counter of the workspace is polled
// (components/LookupWatch.tsx, docs/adr/0065) and ``tasksMoved`` takes that
// right from every answer that names a task or nothing. With nobody watching,
// every lookup asks. The last answer is kept for drawing: a chip shows it
// while the new one is on its way, instead of turning back to source.
// A person's own query (the quick switcher) passes ``refresh`` and always
// asks. Until task d364a976 entries never expired, and a task closed by an
// agent stayed open in the switcher and in every chip until a reload. A
// time-to-live was rejected: it shortens the time the state is wrong and does
// not end it. Not covered: a note renamed or archived while a chip to it is
// on screen, which shows when the document is opened again.
//
// The cache is dropped whenever the active workspace changes, including on
// logout, because a prefix is only unique inside one tenant: an entry
// resolved in workspace A would otherwise route a chip in workspace B to an
// entity that is not there.

import { RESOLVE_ID, lookupCacheKey, lookupPath, referenceLookup } from '../shared'
import type { LookupKind, LookupMatch, LookupOpts, LookupOut } from '../shared'
import { authFetch } from '../api/client'
import { clearOnWorkspaceChange } from './tenantCache'

export type { LookupKind, LookupMatch, LookupOpts, LookupOut }
export { RESOLVE_ID, referenceLookup }
export {
  findAtRefs,
  findHandleRefs,
  formatAtRef,
  isFullUuid,
  isPrefixCandidate,
  parsePrefixQuery,
} from '../shared'
export type { AtKind, AtRef, HandleRef, ParsedPrefixQuery } from '../shared'

// Of every kind: the kinds asked are part of the key, so what is read under a
// key is of the kinds its caller names, which is what the casts below say.
const cache = new Map<string, LookupOut<LookupKind>>()
/** The keys whose answer may be served without asking. */
const fresh = new Set<string>()
const inflight = new Map<string, Promise<LookupOut<LookupKind> | null>>()
const watchers = new Set<() => void>()
/** Told when the first watcher comes or the last one goes. */
const watchedListeners = new Set<() => void>()
/** Counts the moves, so an answer asked before one is not taken for current. */
let moves = 0

function clear(): void {
  cache.clear()
  fresh.clear()
  inflight.clear()
}

clearOnWorkspaceChange(clear)

/** The last answer known, which may be out of date: for drawing. */
export function getCachedLookup<K extends LookupKind = 'task' | 'note'>(
  prefix: string,
  opts: LookupOpts<K> = {},
): LookupOut<K> | undefined {
  return cache.get(lookupCacheKey(prefix, opts)) as LookupOut<K> | undefined
}

/** Whether the answer known may be served without asking again. */
export function lookupIsFresh(prefix: string, opts: LookupOpts<LookupKind> = {}): boolean {
  return fresh.has(lookupCacheKey(prefix, opts))
}

/** Something on screen shows lookups: ``onMoved`` is called when they have to
 *  be asked again. Returns the way to stop. */
export function watchLookups(onMoved: () => void): () => void {
  // One entry per call, even for the same function.
  const watcher = () => onMoved()
  watchers.add(watcher)
  if (watchers.size === 1) for (const l of [...watchedListeners]) l()
  return () => {
    if (!watchers.delete(watcher) || watchers.size) return
    fresh.clear()
    for (const l of [...watchedListeners]) l()
  }
}

/** For ``useSyncExternalStore``: whether anything watches. */
export function onWatchedChange(listener: () => void): () => void {
  watchedListeners.add(listener)
  return () => {
    watchedListeners.delete(listener)
  }
}
export function lookupsWatched(): boolean {
  return watchers.size > 0
}

/** The tasks of the workspace changed: ask again for what names one. An answer
 *  that names nothing goes too, since the task it cites may exist now. */
export function tasksMoved(): void {
  moves += 1
  inflight.clear()
  for (const key of [...fresh]) {
    const matches = cache.get(key)?.matches ?? []
    if (!matches.length || matches.some((m) => m.kind === 'task')) fresh.delete(key)
  }
  for (const w of [...watchers]) w()
}

/** ``refresh`` asks the API even when an answer is fresh, and replaces
 *  the entry with the new answer. For a caller that must not show from
 *  memory: a person's query in the quick switcher, and the list of recent
 *  items, whose rows outlive the entities they name (see lib/recents.ts). */
export async function lookupPrefix<K extends LookupKind = 'task' | 'note'>(
  prefix: string,
  opts: LookupOpts<K> & { signal?: AbortSignal; refresh?: boolean } = {},
): Promise<LookupOut<K> | null> {
  const key = lookupCacheKey(prefix, opts)
  const hit = opts.refresh || !fresh.has(key) ? undefined : getCachedLookup(prefix, opts)
  if (hit) return hit
  const pending = inflight.get(key) as Promise<LookupOut<K> | null> | undefined
  if (pending) return pending
  const asked = moves
  const p = (async () => {
    const res = await authFetch(lookupPath(prefix, opts), { signal: opts.signal })
    if (!res.ok) return null
    const body = (await res.json()) as LookupOut<K>
    // Asked before a move and answered after the answer that replaced it.
    if (asked !== moves && fresh.has(key)) return body
    cache.set(key, body)
    if (asked === moves && watchers.size) fresh.add(key)
    return body
  })()
  inflight.set(key, p)
  try {
    return await p
  } finally {
    if (inflight.get(key) === p) inflight.delete(key)
  }
}

// Test seam: lets unit tests inject a deterministic response without
// hitting the network. Not exported to the prod barrel.
export function _seedCacheForTest(
  prefix: string,
  payload: LookupOut<LookupKind>,
  opts: LookupOpts<LookupKind> = {},
): void {
  cache.set(lookupCacheKey(prefix, opts), payload)
  fresh.add(lookupCacheKey(prefix, opts))
}

export function _clearCacheForTest(): void {
  clear()
}
