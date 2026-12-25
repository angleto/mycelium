import type { ChangeSet } from '@codemirror/state'
import type { SyntaxNode, Tree } from '@lezer/common'

// Which top-level blocks a transaction changed. A layer that keeps what it
// found in the document from one state to the next (the formulas of
// inlineMathPreview.ts, the replacements of wrappedPreview.ts) recomputes these
// and maps the rest, instead of walking the whole syntax tree at every
// keystroke.

export type Extent = { from: number; to: number }

/**
 * The first top-level block of `tree` that ends at or after `pos`: the block
 * containing `pos`, or the next one. Lezer's `childBefore(pos)` is the last
 * child that STARTS before `pos`, which is not the same thing: when a block
 * shrinks and a new one starts before the edit, starting the walk there
 * skips the shrunk block (random session 1155 found it).
 */
export function topBlockFrom(tree: Tree, pos: number): SyntaxNode | null {
  const top = tree.topNode
  const before = top.childBefore(pos)
  if (!before) return top.firstChild
  return before.to >= pos ? before : before.nextSibling
}

/**
 * The extents of the new tree's top-level blocks that have no identical
 * twin in the old tree (same type, same bounds after mapping, untouched by
 * the change). Inline content is parsed per block, so an identical block has
 * identical inline content, and every other block is dirty. A rule limited to
 * the blocks around the change is not enough: inserting one `$$` re-pairs
 * every `$$` line after it, and a block far from the edit can turn into
 * display maths. The property test in inlineMathPreview.test.ts found that.
 *
 * The walk is still local. It starts at the block before the first change
 * and, once past the last change, stops at the first block that has its twin:
 * a boundary between top-level blocks carries no parser state (no container
 * is open there), so from an identical block on, identical text parses
 * identically. Comparing every block of both trees was measured at 15.8 ms
 * per keystroke on a 2 MB note.
 */
export function changedBlocks(oldTree: Tree, newTree: Tree, map?: ChangeSet): Extent[] {
  let firstA = oldTree.length
  let firstB = newTree.length
  let lastB = 0
  if (map) {
    map.iterChangedRanges((fromA, _toA, fromB, toB) => {
      firstA = Math.min(firstA, fromA)
      firstB = Math.min(firstB, fromB)
      lastB = Math.max(lastB, toB)
    })
  } else {
    // A parse step: what differs starts where the shorter tree ends, and the
    // walk may not stop before it.
    firstA = firstB = lastB = Math.min(oldTree.length, newTree.length)
  }
  // Everything before the old block holding the first change is unchanged
  // text parsed from an unchanged start, so the walk starts at that block in
  // both trees (its start is before the change, hence unmapped).
  const start = Math.min(topBlockFrom(oldTree, firstA)?.from ?? firstA, firstB)
  const dirty: Extent[] = []
  let o = topBlockFrom(oldTree, start)
  for (let n = topBlockFrom(newTree, start); n; n = n.nextSibling) {
    // Old blocks are visited once, in step with the new ones.
    let twin = false
    while (o) {
      const touched = map ? map.touchesRange(o.from, o.to) : false
      const from = map ? map.mapPos(o.from, 1) : o.from
      const to = map ? map.mapPos(o.to, -1) : o.to
      if (from > n.from) break
      if (!touched && from === n.from && to === n.to && o.name === n.name) twin = true
      o = o.nextSibling
      if (twin) break
    }
    if (twin && n.from > lastB) break
    if (!twin) dirty.push({ from: n.from, to: n.to })
  }
  return dirty
}

/** The extents sorted, with the ones that touch made one. */
export function merge(rs: Extent[]): Extent[] {
  const out: Extent[] = []
  for (const r of [...rs].sort((x, y) => x.from - y.from)) {
    const last = out[out.length - 1]
    if (last && r.from <= last.to) last.to = Math.max(last.to, r.to)
    else out.push({ ...r })
  }
  return out
}
