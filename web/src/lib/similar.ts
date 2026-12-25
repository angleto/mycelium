import { useSyncExternalStore } from 'react'
import type { components } from '../shared'

/** What the server says a new task or note resembles (docs/adr/0136): for a
 *  person only what is near, so usually an empty list. */
export type Similar = components['schemas']['SimilarOut']

// Kept by the id of the new item, so the screen the person lands on says it,
// be it the list they stay on or the item they opened, until they dismiss it.
const found = new Map<string, Similar[]>()
const listeners = new Set<() => void>()

function changed(): void {
  for (const l of listeners) l()
}

export function rememberSimilar(id: string, similar: Similar[] | null): void {
  if (!similar?.length) return
  found.set(id, similar)
  changed()
}

export function dismissSimilar(id: string): void {
  if (found.delete(id)) changed()
}

function subscribe(l: () => void): () => void {
  listeners.add(l)
  return () => listeners.delete(l)
}

export function useSimilar(id: string | null): Similar[] | undefined {
  return useSyncExternalStore(subscribe, () => (id ? found.get(id) : undefined))
}
