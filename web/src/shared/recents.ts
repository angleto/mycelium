// The recently-opened list, as a contract rather than a store.
//
// Two clients keep one: the SPA's command palette and the extension's
// panel. They cannot share the storage itself -- an extension cannot
// read the app origin's localStorage, and even if it could, one key
// serving two lifecycles is how the cross-workspace bug below happened --
// but they must share the rules, because the rules are where the mistakes
// are.
//
// A STORED ROW IS A KIND AND AN ID, never a title. The list lives on the
// device, where no erasure reaches: a row that kept the title of a note
// kept it after the note was erased for good, in every browser that had
// opened it (docs/adr/0106, point 12). So the title is asked of the API
// (``GET /lookup``, ``resolveRecent`` below) each time the list is shown,
// and an item the API no longer answers for -- erased, or out of the
// caller's reach -- leaves the list and the store. ``toRecentRefs`` reads
// a row an earlier build stored with its title back as a kind and an id,
// which is how each client rewrites what is already on a device.
//
// The cost is one lookup per row each time the list is shown, at most
// RECENTS_MAX, and a list that shows nothing for a row whose lookup
// failed: a title that may no longer exist is not shown from memory.
//
// PER WORKSPACE, not per browser. One flat key listed the notes and
// tasks opened in workspace A while in workspace B, and the ids would
// not have resolved there anyway. Every key this module produces is
// therefore workspace-scoped, and a caller that cannot name a workspace
// gets no key at all rather than a shared one.
//
// Best-effort by design. A parse failure, a quota failure or private
// browsing degrades to "no recents" and never throws: a decorative list
// must not be able to break the surface it decorates.
//
// Pure by contract: this directory is compiled into more than one
// package and must import nothing outside it. Storage and transport are
// the caller's -- localStorage and the SPA's fetch, chrome.storage.local
// and the extension's -- and each supplies the workspace id it is
// currently scoped to.

import type { LookupMatch, LookupOut } from './prefix'

export interface RecentRef {
  kind: 'task' | 'note'
  id: string
}

/** Eight is what fits a palette section without scrolling it, and bounds
 *  the lookups one showing of the list costs. */
export const RECENTS_MAX = 8

const RECENTS_PREFIX = 'mycelium.recents.v2'

/** The prefix of every key an earlier build of the SPA wrote rows WITH
 *  TITLES under: the flat ``mycelium.recents.v1`` and the per-workspace
 *  ``mycelium.recents.v1:<workspace>``. The SPA rewrites them when it
 *  loads; a new key rather than the old one rewritten in place, so a tab
 *  still running the earlier build cannot put a title back where this
 *  build reads. */
export const RECENTS_TITLED_PREFIX = 'mycelium.recents.v1'

export function recentsKey(workspaceId: string | null | undefined): string | null {
  return workspaceId ? `${RECENTS_PREFIX}:${workspaceId}` : null
}

const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i

function asRef(x: unknown): RecentRef | null {
  if (!x || typeof x !== 'object') return null
  const r = x as Record<string, unknown>
  if (r.kind !== 'task' && r.kind !== 'note') return null
  if (typeof r.id !== 'string' || !UUID_RE.test(r.id)) return null
  // Built field by field rather than spread: whatever else a row carries,
  // a title above all, is not carried over.
  return { kind: r.kind, id: r.id.toLowerCase() }
}

function same(a: RecentRef, b: RecentRef): boolean {
  return a.kind === b.kind && a.id === b.id
}

/** Whatever was in storage, as the list this code is willing to keep: a
 *  kind and an id per row, each item once, capped. Anything unrecognised
 *  is dropped row by row rather than failing the whole list, and a row
 *  that carries more than a kind and an id comes back without the rest. */
export function toRecentRefs(stored: unknown): RecentRef[] {
  if (!Array.isArray(stored)) return []
  const out: RecentRef[] = []
  for (const row of stored) {
    const ref = asRef(row)
    if (ref && !out.some((r) => same(r, ref))) out.push(ref)
    if (out.length === RECENTS_MAX) break
  }
  return out
}

/** The list after opening ``item``: most recent first, an item revisited
 *  moved rather than repeated, capped. Whatever else ``item`` carries is
 *  not stored. */
export function withRecent(list: readonly RecentRef[], item: RecentRef): RecentRef[] {
  const ref = asRef(item)
  if (!ref) return [...list]
  return [ref, ...list.filter((r) => !same(r, ref))].slice(0, RECENTS_MAX)
}

/** The list without the items named, as a client removes the ones
 *  ``resolveRecent`` found gone. */
export function withoutRecents(
  list: readonly RecentRef[],
  gone: readonly RecentRef[],
): RecentRef[] {
  return list.filter((r) => !gone.some((g) => same(g, r)))
}

export type RecentResolution =
  | { state: 'shown'; match: LookupMatch }
  /** The API answered and the item is not in the answer, or is a task an
   *  erasure left as a tombstone with no title: erased, deleted or out of
   *  the caller's reach. It leaves the list and the store. */
  | { state: 'gone' }
  /** The request failed. Nothing is shown for the item and it is kept:
   *  a failed request says nothing about the item. */
  | { state: 'unknown' }

/** What to show for ``ref``, given what ``GET /lookup/<id>`` answered
 *  for it (asked with ``{...RESOLVE_ID, kinds: [ref.kind]}``), or null
 *  when the request failed. */
export function resolveRecent(ref: RecentRef, answer: LookupOut | null): RecentResolution {
  if (!answer) return { state: 'unknown' }
  const match = answer.matches.find((m) => m.kind === ref.kind && m.id.toLowerCase() === ref.id)
  if (!match || !match.title?.trim()) return { state: 'gone' }
  return { state: 'shown', match }
}
