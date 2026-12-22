// The SPA's localStorage binding for the recently-opened list.
//
// The rules -- a stored row is a kind and an id and never a title,
// workspace scoping, the cap, what a lookup's answer means for a row --
// live in web/src/shared/recents.ts, because the extension keeps the same
// list against a different store and the rules are where the mistakes
// are. What lives here is the store itself, the transport the titles are
// asked through, and the answer to "which workspace am I in", which are
// the SPA's alone.
//
// Recorded from two places: the palette (every navigation it drives) and
// the task detail route (every task opened). Note detail visits outside
// the palette are not yet recorded.

import {
  RECENTS_TITLED_PREFIX,
  RESOLVE_ID,
  type RecentRef,
  recentsKey,
  resolveRecent,
  toRecentRefs,
  withRecent,
  withoutRecents,
} from '../shared'
import { getSession } from '../auth/session'
import { migrateLegacyStorageKeys } from './legacyStorage'
import { lookupPrefix } from './prefixLookup'

export type { RecentRef }

/** A row of the list as shown: its title and route are the ones the API
 *  answered for it this time, never stored. */
export interface RecentRow extends RecentRef {
  title: string
  route: string
}

function storageKey(): string | null {
  return recentsKey(getSession()?.workspaceId)
}

function read(key: string): RecentRef[] {
  try {
    return toRecentRefs(JSON.parse(localStorage.getItem(key) ?? '[]'))
  } catch {
    return []
  }
}

function write(key: string, refs: RecentRef[]): void {
  if (refs.length) localStorage.setItem(key, JSON.stringify(refs))
  else localStorage.removeItem(key)
}

/** Rewrite what an earlier build stored with titles, in every workspace
 *  this browser holds a list for, not only the one signed in now: a title
 *  left under another workspace's key is still on the device. A row keeps
 *  its kind and id under the current key; the flat key that predates
 *  workspace scoping is dropped rather than folded into whichever
 *  workspace is active, which would list one tenant's items in another. */
function rewriteTitledRows(): void {
  const titled: string[] = []
  for (let i = 0; i < localStorage.length; i += 1) {
    const k = localStorage.key(i)
    if (k?.startsWith(RECENTS_TITLED_PREFIX)) titled.push(k)
  }
  for (const k of titled) {
    const key = recentsKey(k.slice(RECENTS_TITLED_PREFIX.length + 1))
    if (key && localStorage.getItem(key) === null) write(key, read(k))
    localStorage.removeItem(k)
  }
}

// The keys of the build before the rename are moved first: main.tsx moves
// them too, but only once every import, this module included, has run, so
// a ``flow.recents.v1`` row would keep its title until the next load. The
// move is idempotent and never overwrites a key already moved.
migrateLegacyStorageKeys()
try {
  rewriteTitledRows()
} catch {
  /* private mode: nothing was stored to rewrite */
}

export function pushRecent(item: RecentRef): void {
  try {
    const key = storageKey()
    if (!key) return
    write(key, withRecent(read(key), item))
  } catch {
    /* private mode / quota: recents are best-effort */
  }
}

/** The list as it may be shown now: each row's title asked of the API
 *  (``refresh``: never an answer this tab cached before the item was
 *  erased), the rows it no longer answers for removed from the store, and
 *  the rows whose request failed hidden this time and kept. */
export async function resolveRecents(): Promise<RecentRow[]> {
  const key = storageKey()
  if (!key) return []
  const refs = read(key)
  const answers = await Promise.all(
    refs.map((ref) =>
      lookupPrefix(ref.id, { ...RESOLVE_ID, kinds: [ref.kind], refresh: true }).catch(() => null),
    ),
  )
  const rows: RecentRow[] = []
  const gone: RecentRef[] = []
  refs.forEach((ref, i) => {
    const r = resolveRecent(ref, answers[i] ?? null)
    if (r.state === 'shown') {
      rows.push({ ...ref, title: r.match.title ?? '', route: r.match.route_url })
    } else if (r.state === 'gone') {
      gone.push(ref)
    }
  })
  if (gone.length) {
    try {
      // Read again: the list may have changed while the lookups ran.
      write(key, withoutRecents(read(key), gone))
    } catch {
      /* private mode: nothing to remove */
    }
  }
  return rows
}
