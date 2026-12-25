import { api, workspaceHeader } from '../api/client'
import { routeForMention } from './mentions'
import {
  getCachedLookup,
  lookupIsFresh,
  lookupPrefix,
  referenceLookup,
  type LookupKind,
  type LookupOut,
  watchLookups,
} from './prefixLookup'
import { clearOnWorkspaceChange } from './tenantCache'

// What a written reference names (ADR-0096), resolved for the one chip that
// shows it everywhere (components/EntityRef.tsx).
//
// Five kinds, two ways of resolving:
//   * a task, a note or a memory: `/lookup` by prefix, through the shared lookup cache,
//     so the editor's resolver pump, the read view and a table cell ask the
//     network once per code between them;
//   * a tag (`@tag:<code>`) and a person or agent (`@handle`, `@user:handle`):
//     the workspace's tag list and actor directory, fetched once per
//     workspace and matched here. A page cites a handful of them and both
//     lists are short; a per-reference endpoint would be a request per chip.

export type RefKind = 'task' | 'note' | 'tag' | 'user' | 'memory'

export type Target =
  | {
      kind: 'task' | 'note'
      id: string
      label: string
      route: string
      stateName: string | null
      closed: boolean
      archived: boolean
      /** Other entities the same code names; the chip shows the first. */
      others: number
    }
  | { kind: 'memory'; id: string; label: string; route: string; others: number }
  | { kind: 'tag'; id: string; label: string; route: string; color: string | null; others: number }
  | { kind: 'user'; handle: string; label: string; agent: boolean }

/** `undefined` while it is being asked, `null` when it names nothing. */
export type Resolved = Target | null | undefined

function fromLookup(out: LookupOut<LookupKind> | null): Target | null {
  const matches = out?.matches ?? []
  if (!matches.length) return null
  // Tasks before notes; the resolver already orders them so.
  const m = matches.find((x) => x.kind === 'task') ?? matches[0]
  const named = { id: m.id, label: m.title?.trim() || m.id.slice(0, 8), route: m.route_url }
  if (m.kind === 'memory') return { kind: 'memory', ...named, others: matches.length - 1 }
  return {
    kind: m.kind,
    ...named,
    stateName: m.kind === 'task' ? (m.state_name ?? null) : null,
    closed: m.kind === 'task' && m.is_terminal === true,
    archived: m.is_archived,
    others: matches.length - 1,
  }
}

type TagRow = { id: string; name: string; color: string | null }
type ActorRow = { handle: string; kind: string; display_name: string }

let tags: Promise<TagRow[]> | null = null
let actors: Promise<ActorRow[]> | null = null
// The lists once they have arrived, so a chip drawn after that resolves on
// its first frame instead of flashing its pending state.
let tagsNow: TagRow[] | null = null
let actorsNow: ActorRow[] | null = null
clearOnWorkspaceChange(() => {
  tags = null
  actors = null
  tagsNow = null
  actorsNow = null
})

// Both lists are asked inside a promise chain, never directly: the
// workspace header throws when there is no session (signed out, or a test),
// and a synchronous throw here would escape the `.catch` below and reach the
// chip as an unhandled rejection. A list that cannot be read is an empty list
// for this render and is asked again by the next one.
function tagList(): Promise<TagRow[]> {
  tags ??= Promise.resolve()
    .then(() => api.GET('/tags', { params: { header: workspaceHeader() } }))
    .then((r) => {
      tagsNow = (r.data ?? []).map((t) => ({ id: t.id, name: t.name, color: t.color }))
      return tagsNow
    })
    .catch(() => {
      tags = null
      return []
    })
  return tags
}

function actorList(): Promise<ActorRow[]> {
  actors ??= Promise.resolve()
    .then(() =>
      api.GET('/actors', {
        params: { header: workspaceHeader(), query: { include_inactive: true, limit: 500 } },
      }),
    )
    .then((r) => {
      actorsNow = r.data ?? []
      return actorsNow
    })
    .catch(() => {
      actors = null
      return []
    })
  return actors
}

function matchUser(list: ActorRow[], handle: string): Target | null {
  const h = handle.toLowerCase()
  const a = list.find((x) => x.handle.toLowerCase() === h)
  return a
    ? { kind: 'user', handle: a.handle, label: a.display_name || a.handle, agent: a.kind !== 'user' }
    : null
}

function matchTag(list: TagRow[], code: string): Target | null {
  const c = code.toLowerCase().replace(/-/g, '')
  const hits = list.filter((t) => t.id.replace(/-/g, '').startsWith(c))
  if (!hits.length) return null
  const t = hits[0]
  return {
    kind: 'tag',
    id: t.id,
    label: t.name,
    route: routeForMention('tag', t.id),
    color: t.color,
    others: hits.length - 1,
  }
}

/** What a reference resolves to as far as is known, for the first frame:
 *  `undefined` when nothing is. A task's may be out of date (watchTarget). */
export function cachedTarget(code: string, kind: RefKind | null): Resolved {
  if (kind === 'user') return actorsNow ? matchUser(actorsNow, code) : undefined
  if (kind === 'tag') return tagsNow ? matchTag(tagsNow, code) : undefined
  const hit = getCachedLookup(code, referenceLookup(kind))
  return hit === undefined ? undefined : fromLookup(hit)
}

/**
 * What a reference names. ``code`` is the hex code for a task, a note or a
 * tag, and the handle for a person. When the question fails, the last answer
 * known, if there is one.
 */
export async function resolveTarget(code: string, kind: RefKind | null): Promise<Target | null> {
  if (kind === 'user') return matchUser(await actorList(), code)
  if (kind === 'tag') return matchTag(await tagList(), code)
  const opts = referenceLookup(kind)
  const out = await lookupPrefix(code, opts).catch(() => null)
  return fromLookup(out ?? getCachedLookup(code, opts) ?? null)
}

/**
 * Calls ``ask`` now if what ``cachedTarget`` gives is unknown or may be out of
 * date, and again each time it becomes so. Returns the way to stop. The tag
 * list and the actor directory are read once per workspace.
 */
export function watchTarget(code: string, kind: RefKind | null, ask: () => void): () => void {
  if (kind === 'user' || kind === 'tag') {
    if (cachedTarget(code, kind) === undefined) ask()
    return () => {}
  }
  const opts = referenceLookup(kind)
  const askIfStale = () => {
    if (!lookupIsFresh(code, opts)) ask()
  }
  const stop = watchLookups(askIfStale)
  askIfStale()
  return stop
}

/** Fetch the tag list and the actor directory, once per workspace; resolves
 *  when both are known (the editor redraws its chips then). */
export async function loadDirectories(): Promise<void> {
  await Promise.all([tagList(), actorList()])
}
