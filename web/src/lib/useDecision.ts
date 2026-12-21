import type { TFunction } from 'i18next'
import { useEffect, useState } from 'react'

import { api, errMessage, workspaceHeader } from '../api/client'
import type { components } from '../shared'

// Reading one decision request (docs/adr/0122) for the components that
// show it (components/DecisionRequest.tsx), kept apart from them so the
// component module exports components only.

export type Decision = components['schemas']['mycelium_core__operations__decisions__DecisionOut']

/** Who asked, as a person tells one request from another: the identity,
 * and the working session when the server recorded one. Sessions sharing
 * one agent token share its identity, so the identity alone read the same
 * on every row (task 5f5e8241). */
export function askedByText(t: TFunction, d: Decision): string {
  if (!d.worker) return t('decisionRequest.askedBy', { who: d.asked_by })
  return t('decisionRequest.askedByWorker', {
    who: d.asked_by,
    worker: d.worker.label ?? d.worker.id.slice(0, 8),
  })
}

// One read of a request, in the four states a caller has to draw: being
// read, absent (no such request, or not addressed to this person: the
// server answers both 404, as it must), failed, and read.
export type DecisionRead =
  | { state: 'loading' }
  | { state: 'absent' }
  | { state: 'failed'; error: string }
  | { state: 'ready'; decision: Decision }

export async function fetchDecision(id: string): Promise<DecisionRead> {
  const { data, error, response } = await api.GET('/decisions/{decision_id}', {
    params: { header: workspaceHeader(), path: { decision_id: id } },
  })
  if (error) {
    return response.status === 404 ? { state: 'absent' } : { state: 'failed', error: errMessage(error) }
  }
  return { state: 'ready', decision: data }
}

/** The request ``id`` as the server holds it. ``null`` reads nothing and
 *  stays loading (a page that is about to switch workspace). */
export function useDecision(id: string | null): DecisionRead {
  const [read, setRead] = useState<DecisionRead>({ state: 'loading' })
  useEffect(() => {
    let live = true
    if (!id) return
    void fetchDecision(id).then((r) => {
      if (live) setRead(r)
    })
    return () => {
      live = false
    }
  }, [id])
  return read
}
