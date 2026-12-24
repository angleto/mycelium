// Finding a task or a note.
//
// Three branches, and the order they render in is the design:
//
//   1. the CODE branch, when the query looks like an entity code. It is
//      deterministic and cannot be slow -- no embedding, no stemming --
//      so it always paints first. A person who typed an id is not
//      searching, they are opening;
//   2. the RANKED branch, hybrid text plus semantic, fused server-side.
//      Its semantic leg is time-boxed by the server and degrades to text
//      matches, and when that happens the panel says so rather than
//      presenting a thinner answer as the whole answer;
//   3. RECENTS, when there is no query at all. The store keeps a kind and
//      an id per row, never a title: each row's title is asked of the API
//      when the list is shown, and a row it no longer answers for leaves
//      the list and the store (web/src/shared/recents.ts). The pinned item
//      is shown the same way.
//
// What this deliberately does NOT do is hold a copy of the workspace to
// filter locally. The app's palette fetches every task AND every note
// each time it opens; that is affordable inside a page that already
// loaded them and is not affordable here, where the panel must paint in
// the time it takes to press a key.

import {
  RESOLVE_ID,
  lookupPath,
  resolveRecent,
  searchClickBody,
  SEARCH_CLICK_PATH,
  withRecent,
  withoutRecents,
} from '@shared'
import type { LookupMatch, LookupOut, RecentRef } from '@shared'
import { call } from './api'
import { entityRoute } from './config'
import { parseQuery } from '../shared/query'
import { findClients, findProjects } from './scope'
import { storage } from './storage'
import type { EntityRow, FindResult, Result, ScopeSel } from '../shared/protocol'
import type { StoredConnection } from './storage'

const HEX8 = /^[0-9a-f]{4,36}$/i

export function code(id: string): string {
  return id.slice(0, 8)
}

interface SearchHit {
  kind: string
  task_id: string | null
  note_id: string | null
  title: string | null
  snippet: string | null
  tags?: { id: string; kind: string; name: string }[]
}

/** What POST /search may answer, now or after it grows an envelope.
 *
 *  The endpoint returns a bare array and discards the recall meta that the
 *  same server function hands the MCP surface, so a REST caller cannot tell
 *  "nothing was relevant" from "recall degraded in silence". Fixing that
 *  means wrapping the array in an object, and this extension is the reason
 *  the server cannot simply do it: it is installed in a browser and updates
 *  when the store and the user's browser get round to it, not when the
 *  server deploys. `for (const hit of ranked.data)` on an object throws.
 *
 *  So the order is the other way round. This build accepts both shapes; once
 *  it is the one in the field, the server can wrap and this branch becomes
 *  the only one taken. Nothing here reads the meta yet: tolerating the shape
 *  and using it are separate changes, and only the first has to ship first.
 */
type SearchAnswer = SearchHit[] | { hits: SearchHit[] }

export function hitsOf(answer: SearchAnswer): SearchHit[] {
  if (Array.isArray(answer)) return answer
  return Array.isArray(answer?.hits) ? answer.hits : []
}

/** A row for an entity the lookup resolved: the code branch's answer, a
 *  recent item, the pinned item. */
function rowFromMatch(match: LookupMatch): EntityRow {
  return {
    kind: match.kind,
    id: match.id,
    title: match.title ?? code(match.id),
    code: code(match.id),
    route: entityRoute(match.kind, code(match.id)),
    state: match.state_name,
    isArchived: match.is_archived,
  }
}

/** The stored items as they may be shown now, in their order: each one's
 *  title asked of the API, the ones it no longer answers for in ``gone``,
 *  and the ones whose request failed in neither, hidden this time and
 *  kept. At most RECENTS_MAX requests, issued together. */
async function resolveRefs(
  conn: StoredConnection,
  refs: readonly RecentRef[],
): Promise<{ rows: EntityRow[]; gone: RecentRef[] }> {
  const answers = await Promise.all(
    refs.map((ref) =>
      call<LookupOut>(conn, lookupPath(ref.id, { ...RESOLVE_ID, kinds: [ref.kind] })),
    ),
  )
  const rows: EntityRow[] = []
  const gone: RecentRef[] = []
  refs.forEach((ref, i) => {
    const answer = answers[i]
    const r = resolveRecent(ref, answer?.ok ? answer.data : null)
    if (r.state === 'shown') rows.push(rowFromMatch(r.match))
    else if (r.state === 'gone') gone.push(ref)
  })
  return { rows, gone }
}

async function recentRows(conn: StoredConnection): Promise<EntityRow[]> {
  const { rows, gone } = await resolveRefs(conn, await storage.recents(conn.workspaceId))
  if (gone.length) {
    // Read again: an open may have been recorded while the lookups ran.
    const now = await storage.recents(conn.workspaceId)
    await storage.setRecents(conn.workspaceId, withoutRecents(now, gone))
  }
  return rows
}

/** The pinned item as it may be shown now, or null. Unpinned once the API
 *  no longer answers for it; kept, and not shown, when the request failed. */
export async function pinnedRow(conn: StoredConnection): Promise<EntityRow | null> {
  const ref = await storage.pinned(conn.workspaceId)
  if (!ref) return null
  const { rows, gone } = await resolveRefs(conn, [ref])
  if (gone.length) await storage.setPinned(conn.workspaceId, null)
  return rows[0] ?? null
}

function rowFromHit(hit: SearchHit, rank: number): EntityRow | null {
  const kind = hit.kind === 'task' ? 'task' : hit.kind === 'note' ? 'note' : null
  if (!kind) return null
  const id = kind === 'task' ? hit.task_id : hit.note_id
  if (!id) return null
  const project = hit.tags?.find((t) => t.kind === 'project')?.name ?? null
  return {
    kind,
    id,
    title: hit.title ?? code(id),
    code: code(id),
    route: entityRoute(kind, code(id)),
    snippet: hit.snippet,
    projectName: project,
    rank,
  }
}

/** Turn `in:<text>` into the tag it names. Clients first, then
 *  projects: a person typing a client's name means the client, and the
 *  two namespaces do overlap in practice ("Acme" the client and "Acme"
 *  the project). `*` is everything, which is the way OUT of a pinned
 *  focus without touching the pinned selection. */
async function resolveScopeOverride(
  conn: StoredConnection,
  needle: string,
): Promise<ScopeSel['focus'] | 'all' | null> {
  const wanted = needle.trim()
  if (!wanted) return null
  if (wanted === '*') return 'all'

  const clients = await findClients(conn, wanted)
  if (clients.ok && clients.data.length > 0) {
    const hit = clients.data[0]
    if (hit) return { tagId: hit.id, kind: 'client', name: hit.name }
  }
  const projects = await findProjects(conn, wanted)
  if (projects.ok && projects.data.length > 0) {
    const hit = projects.data[0]
    if (hit) return { tagId: hit.id, kind: 'project', name: hit.name }
  }
  return null
}

/** `@name` is a tag on both surfaces, and the server takes ids. One
 *  bounded lookup per name rather than a local index: the panel must not
 *  hold a copy of the workspace to answer a question the server answers
 *  in one call. */
async function resolveTags(conn: StoredConnection, names: string[]): Promise<string[]> {
  const ids: string[] = []
  // Three is generous for a query line and bounds the fan-out. The
  // filter is an AND, so a fourth tag would in any case be narrowing
  // something already narrow.
  for (const name of names.slice(0, 3)) {
    const res = await call<{ id: string; name: string }[]>(conn, '/tags', {
      query: { q: name, limit: '5' },
    })
    if (!res.ok) continue
    const exact = res.data.find((t) => t.name.toLowerCase() === name.toLowerCase())
    const chosen = exact ?? res.data[0]
    if (chosen) ids.push(chosen.id)
  }
  return ids
}

export async function query(
  conn: StoredConnection,
  scope: ScopeSel,
  q: string,
  signal?: AbortSignal,
): Promise<Result<FindResult>> {
  const parsed = parseQuery(q)
  const needle = parsed.text.trim()
  if (!needle && !parsed.tags.length && !parsed.scope) {
    return {
      ok: true,
      data: { rows: await recentRows(conn), rankedCount: 0, degraded: false },
    }
  }

  const rows: EntityRow[] = []
  const seen = new Set<string>()

  if (HEX8.test(needle)) {
    // include_archived, always: the archive shelf must not hide an
    // entity from its own identifier. Resolving an id asks "what IS
    // this", and the answer cannot depend on where it was filed.
    const res = await call<LookupOut>(
      conn,
      lookupPath(needle, { ...RESOLVE_ID, kinds: ['task', 'note'] }),
      { signal },
    )
    if (res.ok) {
      for (const match of res.data.matches) {
        const row = rowFromMatch(match)
        if (!seen.has(row.route)) {
          seen.add(row.route)
          rows.push(row)
        }
      }
    }
  }

  // An inline `in:` overrides the pinned selection for THIS query only:
  // it never writes the persistent scope, so a person can look outside
  // their focus without losing it.
  const override = parsed.scope ? await resolveScopeOverride(conn, parsed.scope.needle) : null
  const effective = override === 'all' ? null : (override ?? scope.focus)
  const focusTag = effective?.tagId
  const tagIds = [...(focusTag ? [focusTag] : []), ...(await resolveTags(conn, parsed.tags))]

  const ranked = await call<SearchAnswer>(conn, '/search', {
    method: 'POST',
    read: true,
    body: {
      // The focus contributes ONE tag id. See scope.ts: the server's tag
      // filter is an AND, so a client plus its projects matches nothing.
      // Explicit @tags are ANDed on top, which is what they mean here and
      // on /tasks alike.
      q: needle || parsed.tags.join(' '),
      kinds: parsed.kinds,
      tag_ids: tagIds,
      include_archived: parsed.includeArchived,
      limit: 20,
      operation_id: 'ext-find',
    },
    // A project focus must ALSO scope note retrieval, which the server
    // narrows by project rather than by tag. A client focus cannot: a
    // client spans several projects and note hits take one. The panel
    // says so instead of quietly under-returning.
    projectId: effective?.kind === 'project' ? focusTag : undefined,
    signal,
  })

  if (!ranked.ok) {
    // The code branch may already have an answer worth showing. A failed
    // ranked search on top of a resolved id is a notice, not a blank.
    if (rows.length) return { ok: true, data: { rows, rankedCount: 0, degraded: true } }
    return ranked
  }

  const hits = hitsOf(ranked.data)
  let rank = 0
  for (const hit of hits) {
    rank += 1
    const row = rowFromHit(hit, rank)
    if (!row || seen.has(row.route)) continue
    seen.add(row.route)
    rows.push(row)
  }

  return {
    ok: true,
    data: {
      rows,
      rankedCount: hits.length,
      degraded: false,
      // Atoms the panel could not honour. Shown rather than dropped in
      // silence: the query that ran is not the query that was typed, and
      // the person is the only one who can tell whether that matters.
      unresolved: parsed.unresolved,
      scope: effective,
    },
  }
}

/** Record an open: the recents list, and -- only for a ranked row -- the
 *  server's recall telemetry. A recents row and a code resolution have no
 *  rank, and reporting a fabricated one would poison the sensor rather
 *  than merely miss a data point. */
export async function opened(
  conn: StoredConnection,
  row: EntityRow,
  q: string,
  rankedCount: number,
): Promise<void> {
  const before = await storage.recents(conn.workspaceId)
  await storage.setRecents(conn.workspaceId, withRecent(before, { kind: row.kind, id: row.id }))

  if (row.rank === undefined) return
  void call(conn, SEARCH_CLICK_PATH, {
    method: 'POST',
    body: searchClickBody({
      q,
      hitKind: row.kind,
      hitId: row.id,
      rank: row.rank,
      resultCount: rankedCount,
    }),
  })
}
