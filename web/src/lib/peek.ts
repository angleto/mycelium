import { useSyncExternalStore } from 'react'

/** A task or a note to open in the peek dialog, with the title it shows
 *  before anything is fetched. */
export type PeekTarget = { kind: 'task' | 'note'; id: string; title: string }

// The peek dialogs opened from a place with no router above it: a chip in
// the visual editor is a widget, its own React root, and cannot mount the
// detail screen there. It asks for it here, and PeekHost (inside AppShell,
// under the router and the app's providers) mounts the same dialog
// PeekButton mounts. A stack, because a chip inside a peeked task opens a
// second dialog over the first, and closing it gives the first one back.

type Entry = PeekTarget & { key: number }

let stack: readonly Entry[] = []
let next = 1
const listeners = new Set<() => void>()

function emit(): void {
  for (const l of listeners) l()
}

export function openPeek(target: PeekTarget): void {
  stack = [...stack, { ...target, key: next++ }]
  emit()
}

export function closePeek(key: number): void {
  stack = stack.filter((e) => e.key !== key)
  emit()
}

function subscribe(l: () => void): () => void {
  listeners.add(l)
  return () => listeners.delete(l)
}

export function usePeekStack(): readonly Entry[] {
  return useSyncExternalStore(
    subscribe,
    () => stack,
    () => stack,
  )
}

/** Test helper: an empty stack. */
export function _resetPeekForTest(): void {
  stack = []
  emit()
}
