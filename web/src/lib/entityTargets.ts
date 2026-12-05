import { api, workspaceHeader } from '../api/client'
import { routeForMention } from './mentions'
import {
  getCachedLookup,
  lookupPrefix,
  RESOLVE_ID,
  type LookupMatch,
  type LookupOpts,
  type LookupOut,
} from './prefixLookup'
import { clearOnWorkspaceChange } from './tenantCache'

// What a written reference names (ADR-0096), resolved for the one chip that
// shows it everywhere (components/EntityRef.tsx).
//
// Four kinds, two ways of resolving:
//   * a task or a note: `/lookup` by prefix, through the shared lookup cache,
//     so the editor's resolver pump, the read view and a table cell ask the
//     network once per code between them;
//   * a tag (`@tag:<code>`) and a person or agent (`@handle`, `@user:handle`):
//     the workspace's tag list and actor directory, fetched once per
//     workspace and matched here. A page cites a handful of them and both
//     lists are short; a per-reference endpoint would be a request per chip.

export type RefKind = 'task' | 'note' | 'tag' | 'user'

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
  | { kind: 'tag'; id: string; label: string; route: string; color: string | null; others: number }
  | { kind: 'user'; handle: string; label: string; agent: boolean }

/** `undefined` while it is being asked, `null` when it names nothing. */
export type Resolved = Target | null | undefined

export function lookupOptsFor(kind: RefKind | null): LookupOpts {
  return kind === 'task' || kind === 'note' ? { ...RESOLVE_ID, kinds: [kind] } : RESOLVE_ID
}

function fromLookup(out: LookupOut | null): Target | null {
  const matches = out?.matches ?? []
  if (!matches.length) return null
  // Tasks before notes; the resolver already orders them so.
  const m: LookupMatch = matches.find((x) => x.kind === 'task') ?? matches[0]
  return {
    kind: m.kind,
    id: m.id,
    label: m.title?.trim() || m.id.slice(0, 8),
    route: m.route_url,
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

/** What a reference resolves to, if it is already known: `undefined` when
 *  it has to be asked. */
export function cachedTarget(code: string, kind: RefKind | null): Resolved {
  if (kind === 'user') return actorsNow ? matchUser(actorsNow, code) : undefined
  if (kind === 'tag') return tagsNow ? matchTag(tagsNow, code) : undefined
  const hit = getCachedLookup(code, lookupOptsFor(kind))
  return hit === undefined ? undefined : fromLookup(hit)
}

/**
 * What a reference names. ``code`` is the hex code for a task, a note or a
 * tag, and the handle for a person.
 */
export async function resolveTarget(code: string, kind: RefKind | null): Promise<Target | null> {
  if (kind === 'user') return matchUser(await actorList(), code)
  if (kind === 'tag') return matchTag(await tagList(), code)
  return fromLookup(await lookupPrefix(code, lookupOptsFor(kind)).catch(() => null))
}

/** Fetch the tag list and the actor directory, once per workspace; resolves
 *  when both are known (the editor redraws its chips then). */
export async function loadDirectories(): Promise<void> {
  await Promise.all([tagList(), actorList()])
}

// ------------------------------------------------------------- preview

export type Preview = {
  title: string
  state: string | null
  projects: string[]
  /** The body's first paragraph, as plain text. */
  excerpt: string
}

/**
 * The first paragraph of a markdown body, as text a person reads at a
 * glance: headings, fences, tables and front matter are skipped, and the
 * markup that is only typography is dropped.
 */
export function firstParagraph(md: string, cap = 360): string {
  const blocks = md.replace(/\r\n?/g, '\n').split(/\n\s*\n/)
  let inFence = false
  for (const raw of blocks) {
    const b = raw.trim()
    if (!b) continue
    const fences = (b.match(/^(```|~~~)/gm) ?? []).length
    if (inFence || /^(```|~~~)/.test(b)) {
      if (fences % 2 === 1) inFence = !inFence
      continue
    }
    if (/^(#{1,6}\s|\||---|<!--|\$\$)/.test(b)) continue
    const text = b
      .replace(/!\[[^\]]*\]\([^)]*\)/g, '')
      .replace(/\[([^\]]*)\]\([^)]*\)/g, '$1')
      .replace(/[*_~`]+/g, '')
      .replace(/^\s*(?:[-+*]|\d+\.)\s+/gm, '')
      .replace(/^>\s?/gm, '')
      .replace(/\s+/g, ' ')
      .trim()
    if (!text) continue
    return text.length > cap ? `${text.slice(0, cap - 1).trimEnd()}…` : text
  }
  return ''
}

/** The preview of a task or a note: asked when the eye is pressed, never
 *  before, since it is a full read of the entity. */
export async function loadPreview(kind: 'task' | 'note', id: string): Promise<Preview | null> {
  const header = workspaceHeader()
  if (kind === 'task') {
    const r = await api.GET('/tasks/{task_id}', { params: { header, path: { task_id: id } } })
    const t = r.data
    if (!t) return null
    return {
      title: t.title,
      state: t.state,
      projects: (t.tags ?? []).filter((g) => g.kind === 'project').map((g) => g.name),
      excerpt: firstParagraph(t.description ?? ''),
    }
  }
  const r = await api.GET('/notes/{note_id}', { params: { header, path: { note_id: id } } })
  const n = r.data
  if (!n) return null
  const body = (n.parts ?? []).map((p) => p.body ?? '').join('\n\n') || n.summary || ''
  return {
    title: n.title ?? '',
    state: null,
    projects: (n.tags ?? []).filter((g) => g.kind === 'project').map((g) => g.name),
    excerpt: firstParagraph(body),
  }
}
