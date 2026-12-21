// The order of the quick switcher's rows (task cf2e1540): one list by how
// likely each row is to be the one sought, never grouped by kind.
//
// Measured on 2.5 at 2026-12-04: the palette grouped rows into a task
// section and a note section, tasks first, and cut the total at 20. A note's
// exact code therefore landed after every task that cites the code in its
// text, and after 20 such tasks it was not shown at all, although the server
// had ranked it first (``/lookup`` resolves a code deterministically).
//
// The tiers, most probable first; within a tier the source's own order:
//   0. the entity whose code the query is (``/lookup``);
//   1. a task or note whose title IS the query (case-insensitive);
//   2. the server's ranked hits, tasks and notes interleaved by their rank;
//   3. the instant title-substring matches over the loaded titles.
// A route appears once, at the first tier that produced it. The kind is a
// label on the row. Nothing is cut here: the list scrolls.

export type PaletteKind = 'task' | 'note'

export interface PaletteRow {
  key: string
  kind: PaletteKind
  id: string
  title: string
  route: string
  /** 'recent' rows are the empty-query list; every other row is a result. */
  recent?: boolean
  code?: string
  matchedLen?: number
  sub?: string
  snippet?: string
  /** 1-based rank in the server's list, for server rows only (click telemetry). */
  serverRank?: number
}

export interface IdMatch {
  kind: PaletteKind
  id: string
  title: string
  route: string
  sub?: string
}

export interface ServerHit {
  kind: PaletteKind
  id: string
  title: string
  rank: number
  snippet?: string
}

export interface TitleEntry {
  kind: PaletteKind
  id: string
  title: string
}

export function rankPaletteRows(input: {
  needle: string
  idMatches: IdMatch[]
  serverHits: ServerHit[]
  titles: TitleEntry[]
}): PaletteRow[] {
  const needle = input.needle.trim().toLowerCase()
  const out: PaletteRow[] = []
  const seen = new Set<string>()
  // One row per entity: by route, and by kind and id, since a code's route
  // may be a review page rather than the entity's own.
  const add = (r: PaletteRow) => {
    const entity = `${r.kind}:${r.id}`
    if (seen.has(r.route) || seen.has(entity)) return
    seen.add(r.route)
    seen.add(entity)
    out.push(r)
  }
  const routeOf = (kind: PaletteKind, id: string) =>
    kind === 'task' ? `/tasks/${id}` : `/notes/${id}`

  const bare = needle.replace(/-/g, '')
  for (const m of input.idMatches) {
    add({
      key: `id-${m.kind}-${m.id}`,
      kind: m.kind,
      id: m.id,
      title: m.title,
      route: m.route,
      code: m.id.replace(/-/g, '').slice(0, 8),
      matchedLen: Math.min(bare.length, 8),
      sub: m.sub,
    })
  }
  for (const e of input.titles) {
    if (e.title.trim().toLowerCase() === needle) {
      add({ key: `x-${e.kind}-${e.id}`, kind: e.kind, id: e.id, title: e.title, route: routeOf(e.kind, e.id) })
    }
  }
  for (const h of [...input.serverHits].sort((a, b) => a.rank - b.rank)) {
    add({
      key: `s-${h.kind}-${h.id}`,
      kind: h.kind,
      id: h.id,
      title: h.title || h.id,
      route: routeOf(h.kind, h.id),
      snippet: h.snippet,
      serverRank: h.rank,
    })
  }
  for (const e of input.titles) {
    if (e.title.toLowerCase().includes(needle)) {
      add({ key: `t-${e.kind}-${e.id}`, kind: e.kind, id: e.id, title: e.title, route: routeOf(e.kind, e.id) })
    }
  }
  return out
}
