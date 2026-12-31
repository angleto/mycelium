import { api, workspaceHeader } from '../api/client'
import { findNotes } from '../api/notes'
import { lookupPrefix, parsePrefixQuery } from './prefixLookup'

// The two typeahead searches the editors share.
//
// They used to live inside RichEditor.tsx, next to the tiptap Suggestion
// plugins that were their only caller. The markdown source surface needs the
// same two searches for its own completion sources, and a second copy would
// be a second set of answers to "what can I link to from here" -- so they
// moved out. Nothing about them is rendering; they are data.

/** What an `@` reference can name (ADR-0096). A person is named by handle,
 *  so for a `user` candidate ``id`` IS the handle. */
export type AtTarget = 'task' | 'note' | 'tag' | 'user'
export type Cand = { kind: AtTarget; id: string; label: string }

/**
 * The `@` typeahead's search. Without a type it offers what an untyped
 * reference can name -- tasks, notes and people -- and no tags: an untyped
 * code resolves only to a task or a note, so a tag has to be written typed
 * (`@tag:`) and is offered only when the writer typed that type. With a
 * type, it offers that type alone: the disambiguation the typed form exists
 * for.
 */
export async function searchCandidates(query: string, only: AtTarget | null = null): Promise<Cand[]> {
  const h = workspaceHeader()
  const want = (k: AtTarget) => (only ? only === k : k !== 'tag')
  const none = Promise.resolve(null)
  const [tk, tg, nt, ac] = await Promise.all([
    want('task') ? api.GET('/tasks', { params: { header: h } }) : none,
    want('tag') ? api.GET('/tags', { params: { header: h } }) : none,
    want('note') ? noteCandidates(query) : Promise.resolve([]),
    want('user')
      ? api.GET('/actors', { params: { header: h, query: { q: query.trim() || null, limit: 8 } } })
      : none,
  ])
  const q = query.trim().toLowerCase()
  const out: Cand[] = []
  const seen = new Set<string>()
  // A code already typed after the `@` resolves first, so the writer sees
  // what it names before the title matches.
  const kinds = (['task', 'note'] as const).filter(want)
  const parsed = parsePrefixQuery(q)
  if (kinds.length && parsed) {
    const narrowed =
      parsed.kind === 'task' || parsed.kind === 'note'
        ? kinds.filter((k) => k === parsed.kind)
        : kinds
    if (narrowed.length) {
      const res = await lookupPrefix(parsed.prefix, { kinds: [...narrowed] })
      for (const m of res?.matches ?? []) {
        seen.add(m.id)
        out.push({ kind: m.kind, id: m.id, label: m.title ?? m.id })
      }
    }
  }
  for (const t of tk?.data ?? []) {
    if (seen.has(t.id)) continue
    if (!q || t.title.toLowerCase().includes(q)) {
      out.push({ kind: 'task', id: t.id, label: t.title })
    }
  }
  for (const n of nt) if (!seen.has(n.id)) out.push({ kind: 'note', id: n.id, label: n.label })
  for (const a of ac?.data ?? []) {
    out.push({ kind: 'user', id: a.handle, label: a.display_name || a.handle })
  }
  for (const g of tg?.data ?? []) {
    if (!q || g.name.toLowerCase().includes(q)) {
      out.push({ kind: 'tag', id: g.id, label: g.name })
    }
  }
  return out.slice(0, 8)
}

export type EntityCand = { kind: 'task' | 'note'; id: string; label: string }

export async function searchEntities(query: string): Promise<EntityCand[]> {
  const q = query.trim()
  const out: EntityCand[] = []
  const seen = new Set<string>()
  const take = (kind: 'task' | 'note', id: string, label: string) => {
    const key = `${kind}:${id}`
    if (seen.has(key)) return
    seen.add(key)
    out.push({ kind, id, label })
  }
  // A hex prefix resolves deterministically via /lookup, shown first.
  const parsed = parsePrefixQuery(q)
  if (parsed) {
    const kinds =
      parsed.kind === 'task' || parsed.kind === 'note' ? [parsed.kind] : (['task', 'note'] as const)
    const res = await lookupPrefix(parsed.prefix, { kinds: [...kinds] })
    for (const m of res?.matches ?? []) take(m.kind, m.id, m.title ?? m.id)
  }
  // Title substring over the workspace's tasks + notes (same instant
  // client-side filter the @-mention and the Cmd+K palette use).
  const h = workspaceHeader()
  const [tk, nt] = await Promise.all([
    api.GET('/tasks', { params: { header: h } }),
    noteCandidates(q),
  ])
  const lc = q.toLowerCase()
  for (const t of tk.data ?? []) {
    if (!lc || t.title.toLowerCase().includes(lc)) take('task', t.id, t.title)
  }
  for (const n of nt) take('note', n.id, n.label)
  return out.slice(0, 8)
}

/** Notes for a typeahead, asked of the server so an old note is findable:
 * the list's first page holds only the newest. The server matches the
 * title, any part and tag names; a title match is what a person typing a
 * name means, so those come first. */
async function noteCandidates(query: string): Promise<{ id: string; label: string }[]> {
  const lc = query.trim().toLowerCase()
  const rows = await findNotes(query, 20)
  const labelled = rows.map((n) => ({ id: n.id, label: n.title ?? n.kind }))
  const inTitle = labelled.filter((n) => !lc || n.label.toLowerCase().includes(lc))
  const elsewhere = labelled.filter((n) => lc && !n.label.toLowerCase().includes(lc))
  return [...inTitle, ...elsewhere]
}
