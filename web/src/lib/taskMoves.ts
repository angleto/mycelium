import { useCallback, useEffect, useState } from 'react'
import { api, errCode, errMessage, errParam, workspaceHeader } from '../api/client'
import { useSession } from '../auth/useSession'
import i18n from '../i18n'
import type { components } from '../shared'
import { decideAndClose as decideAndCloseOnServer } from './decisions'
import { fmtDateTime } from './tz'

type State = components['schemas']['StateOut']

// Where a task may go from where it is, for every control that moves one
// (task 774fed68): the task's page, the list's row, the board, the selection.
//
// The graph is every workflow of the workspace, keyed by state id. A state
// belongs to exactly one workflow, and a task's state belongs to the task's
// effective workflow (the server realigns the state when a project changes
// workflow), so the arcs out of a task's state ARE its workflow's arcs out
// of it: a project with its own workflow is read as such, not as the
// default. Reading only the default, as the list did, left a task of a
// project workflow with no control at all and the page with every state of
// the workflow, reachable or not.
//
// What the graph cannot see is the rest of the server's guard (a hold, a
// close's evidence, an escalation): those are answered by the move itself,
// and the answer is shown beside the control that asked.

export type TransitionGraph = {
  ready: boolean
  stateById: Map<string, State>
  /** The states one transition away, in the board's order. */
  nextOf: (stateId: string) => State[]
}

/** What a closing state asks beyond the move (``close_evidence``). */
export function evidenceOf(s: State | undefined): 'duplicate_of' | 'person_decision' | null {
  const e = s?.close_evidence
  return e === 'duplicate_of' || e === 'person_decision' ? e : null
}

export function useTransitionGraph(): TransitionGraph {
  const session = useSession()
  const activeId = session?.workspaceId
  const [graph, setGraph] = useState<{
    ready: boolean
    stateById: Map<string, State>
    next: Map<string, State[]>
  }>({ ready: false, stateById: new Map(), next: new Map() })

  useEffect(() => {
    if (!activeId) return
    let active = true
    void (async () => {
      const h = workspaceHeader()
      const wfs = await api.GET('/workflows', { params: { header: h } })
      if (!active || !wfs.data) return
      const loaded = await Promise.all(
        wfs.data.map((w) =>
          Promise.all([
            api.GET('/workflows/{workflow_id}/states', {
              params: { header: h, path: { workflow_id: w.id } },
            }),
            api.GET('/workflows/{workflow_id}/transitions', {
              params: { header: h, path: { workflow_id: w.id } },
            }),
          ]),
        ),
      )
      if (!active) return
      const stateById = new Map<string, State>()
      const next = new Map<string, State[]>()
      for (const [st, tr] of loaded) {
        const states = st.data ?? []
        for (const s of states) stateById.set(s.id, s)
        const out = new Map<string, Set<string>>()
        for (const e of tr.data ?? []) {
          if (!out.has(e.from_state_id)) out.set(e.from_state_id, new Set())
          out.get(e.from_state_id)!.add(e.to_state_id)
        }
        for (const [from, tos] of out) {
          next.set(
            from,
            states.filter((s) => tos.has(s.id)),
          )
        }
      }
      setGraph({ ready: true, stateById, next })
    })()
    return () => {
      active = false
    }
  }, [activeId])

  const { ready, stateById, next } = graph
  const nextOf = useCallback((stateId: string) => next.get(stateId) ?? [], [next])
  return { ready, stateById, nextOf }
}

/** What a selection of tasks can be moved to at once: the states every one
 *  of them reaches from where it is, in the board's order of the first.
 *  A state that names each task's own original (``duplicate_of``) is not
 *  offered (``targets``) but reported (``byDuplicate``), since one value
 *  cannot be the original of every task in the selection. */
export function bulkMoves(
  stateIds: string[],
  graph: Pick<TransitionGraph, 'nextOf'>,
): { reachable: State[]; targets: State[]; byDuplicate?: State } {
  const reachable = stateIds.length
    ? stateIds
        .map((id) => graph.nextOf(id))
        .reduce((acc, next) => acc.filter((s) => next.some((n) => n.id === s.id)))
    : []
  return {
    reachable,
    targets: reachable.filter((s) => evidenceOf(s) !== 'duplicate_of'),
    byDuplicate: reachable.find((s) => evidenceOf(s) === 'duplicate_of'),
  }
}

export type MovableTask = { id: string; version: number; state_id: string; state: string }

export type Evidence = { duplicate_of?: string; decision_id?: string }

export type MoveState = {
  /** A closing state chosen and waiting for what it asks. */
  pending?: State
  /** The server's refusal of the last move, as a person reads it. */
  error?: string
  busy?: boolean
}

export type TaskMoves = {
  get: (taskId: string) => MoveState
  /** The control chose ``toId``: a state that asks for evidence opens the
   *  field for it, any other is moved to at once. */
  choose: (task: MovableTask, toId: string) => void
  submit: (task: MovableTask, toId: string, evidence: Evidence) => Promise<boolean>
  /** A person's decision that the task is not to be done, and the close
   *  citing it, as one request: refused, neither is recorded. */
  decideAndClose: (task: MovableTask, toId: string, reason: string) => Promise<boolean>
  cancel: (taskId: string) => void
}

/** The refusal of a move, in words: the server's own message, which names
 *  the move and the states allowed (``params`` ``from_state``, ``to_state``,
 *  ``allowed``) in the caller's language; a hold, which the server words
 *  for agents, in the person's terms. */
export function moveRefusal(error: unknown, status: number): string {
  if (errCode(error) === 'task.lease.held_by_other') {
    const holder = errParam(error, 'holder')
    const until = errParam(error, 'expires_at')
    return holder && until
      ? i18n.t('tasks.heldConflict', { holder, until: fmtDateTime(until) })
      : i18n.t('tasks.heldConflictNoDetail')
  }
  if (errCode(error) === 'conflict.stale_version' || (status === 409 && !errCode(error))) {
    return i18n.t('tasks.conflict')
  }
  return errMessage(error)
}

/** One controller for every task a view can move. The state of each move
 *  lives here, keyed by task, so the select, the board's drop and the
 *  selection all report a refusal at the task it is about. ``onMoved``
 *  reloads whatever the view shows; it is called after a refusal too,
 *  because a refusal for a stale version or a hold means the view is out
 *  of date. */
export function useTaskMoves(
  graph: TransitionGraph,
  onMoved: (taskId: string) => Promise<void> | void,
): TaskMoves {
  const [moves, setMoves] = useState<Map<string, MoveState>>(new Map())

  const put = useCallback((taskId: string, m: MoveState | null) => {
    setMoves((prev) => {
      const n = new Map(prev)
      if (m) n.set(taskId, m)
      else n.delete(taskId)
      return n
    })
  }, [])

  const submit = useCallback(
    async (task: MovableTask, toId: string, evidence: Evidence): Promise<boolean> => {
      put(task.id, { pending: graph.stateById.get(toId), busy: true })
      const { error, response } = await api.POST('/tasks/{task_id}/state', {
        params: { header: workspaceHeader(), path: { task_id: task.id } },
        body: { expected_version: task.version, state_id: toId, ...evidence },
      })
      if (error) {
        // The control goes back to the state the task is in: the pending
        // target is dropped, and the select is controlled by the task.
        put(task.id, { error: moveRefusal(error, response.status) })
        await onMoved(task.id)
        return false
      }
      put(task.id, null)
      await onMoved(task.id)
      return true
    },
    [graph, onMoved, put],
  )

  const choose = useCallback(
    (task: MovableTask, toId: string) => {
      if (toId === task.state_id) {
        put(task.id, null)
        return
      }
      const target = graph.stateById.get(toId)
      if (evidenceOf(target)) {
        put(task.id, { pending: target })
        return
      }
      void submit(task, toId, {})
    },
    [graph, put, submit],
  )

  const decideAndClose = useCallback(
    async (task: MovableTask, toId: string, reason: string): Promise<boolean> => {
      put(task.id, { pending: graph.stateById.get(toId), busy: true })
      // One request: the server records the decision and the close
      // together or neither, so a refused close leaves no decision.
      const { error, status } = await decideAndCloseOnServer(
        [{ task_id: task.id, expected_version: task.version, state_id: toId }],
        reason,
      )
      if (error) {
        put(task.id, { error: moveRefusal(error, status) })
        await onMoved(task.id)
        return false
      }
      put(task.id, null)
      await onMoved(task.id)
      return true
    },
    [graph, onMoved, put],
  )

  const get = useCallback((taskId: string) => moves.get(taskId) ?? {}, [moves])
  const cancel = useCallback((taskId: string) => put(taskId, null), [put])
  return { get, choose, submit, decideAndClose, cancel }
}
