import { useCallback, useEffect, useRef, useState } from 'react'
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
  /** The workflows could not be read: no move is offered, and the controls
   *  say why. */
  failed?: boolean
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
    failed?: boolean
    stateById: Map<string, State>
    next: Map<string, State[]>
  }>({ ready: false, stateById: new Map(), next: new Map() })

  useEffect(() => {
    if (!activeId) return
    let active = true
    void (async () => {
      let loaded
      // A load that throws (the network is down) leaves the graph not
      // ready and says so beside every control that reads it
      // (``failed``), never an unhandled rejection.
      try {
        const h = workspaceHeader()
        const wfs = await api.GET('/workflows', { params: { header: h } })
        if (!active || !wfs.data) return
        loaded = await Promise.all(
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
      } catch {
        if (active) setGraph((g) => ({ ...g, failed: true }))
        return
      }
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

  const { ready, failed, stateById, next } = graph
  const nextOf = useCallback((stateId: string) => next.get(stateId) ?? [], [next])
  return { ready, failed, stateById, nextOf }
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
  /** The move ended (its outcome is known) but the view could not read the
   *  task again, so what it shows may be out of date. */
  rereadFailed?: boolean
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
 *  for agents, in the person's terms. A refusal the server did not word
 *  (an empty body, a proxy's HTML page) is named by its status: the typed
 *  client already turns it into the envelope ``http.unworded``
 *  (api/client.ts), and an answer that did not go through it gets the
 *  same sentence here. */
export function moveRefusal(error: unknown, status: number): string {
  if (errCode(error) === 'task.lease.held_by_other') {
    const holder = errParam(error, 'holder')
    const until = errParam(error, 'expires_at')
    return holder && until
      ? i18n.t('tasks.heldConflict', { holder, until: fmtDateTime(until) })
      : i18n.t('tasks.heldConflictNoDetail')
  }
  if (errCode(error) === 'concurrency.stale_version' || (status === 409 && !errCode(error))) {
    return i18n.t('tasks.conflict')
  }
  const worded =
    error !== null && typeof error === 'object' && ('code' in error || 'detail' in error)
  return worded ? errMessage(error) : i18n.t('error.unworded', { status })
}

/** How a move ended: recorded, or refused with the reason a person reads.
 *  ``error`` is the server's answer when there was one, for a caller that
 *  needs a parameter of it (the task a refused act is about). */
export type MoveOutcome = { ok: true } | { ok: false; refusal: string; error?: unknown }

/** What a move's request answered: the HTTP status, and the parsed body of
 *  a refusal when there was one. */
export type MoveAnswer = { error?: unknown; status: number }

/** Send one move and say how it ended, whatever happens to the request.
 *
 *  The outcome is the HTTP status (2xx, which is what ``Response.ok``
 *  means), and ``error`` only supplies the words. openapi-fetch 0.17 sets
 *  ``error`` to ``''`` for a refusal with an empty body and leaves it
 *  ``undefined`` with ``Content-Length: 0``: both falsy, so testing
 *  ``error`` took a bare 502 from a proxy for a recorded move (second
 *  verification of task 774fed68).
 *
 *  A request that throws (the network is down, the connection drops before
 *  the answer, openapi-fetch rethrows) is a refusal like a 4xx one, worded
 *  as the move not having reached the server: it may have reached it and
 *  lost its answer, which is why every caller rereads the task after. This
 *  is the one place a move's request is awaited, so a control, the board's
 *  drop and the selection's loop cannot be left waiting on a request that
 *  never answers in words. Not a retry: a move that may have been recorded
 *  is not sent twice. */
export async function sendMove(request: () => Promise<MoveAnswer>): Promise<MoveOutcome> {
  try {
    const { error, status } = await request()
    if (status >= 200 && status < 300) return { ok: true }
    return { ok: false, refusal: moveRefusal(error, status), error }
  } catch {
    return { ok: false, refusal: i18n.t('taskMove.unreached') }
  }
}

/** One controller for every task a view can move. The state of each move
 *  lives here, keyed by task, so the select, the board's drop and the
 *  selection all report a refusal at the task it is about. ``onMoved``
 *  reloads whatever the view shows; it is called after a refusal too,
 *  because a refusal for a stale version or a hold means the view is out
 *  of date.
 *
 *  No method of the controller rejects: a move ends in words beside its
 *  control whatever happens to its request or to the reread after it, so a
 *  control may hand the promise to ``void``. */
export function useTaskMoves(
  graph: TransitionGraph,
  onMoved: (taskId: string) => Promise<void> | void,
): TaskMoves {
  const [moves, setMoves] = useState<Map<string, MoveState>>(new Map())
  // The latest move started on each task. Two moves can be in flight on one
  // task (a second drop on the board before the first is answered), and only
  // the latest writes the control's state: the earlier one answering first
  // used to clear the busy flag of the one still in flight. The earlier
  // answer is not lost, the reread after it shows what the server recorded.
  // Refusing the second move at the controller was the alternative; the
  // second verification of task 774fed68 pins that the second request is
  // sent, and the server is what refuses it as stale.
  const latest = useRef(new Map<string, number>())

  const put = useCallback((taskId: string, m: MoveState | null) => {
    setMoves((prev) => {
      const n = new Map(prev)
      if (m) n.set(taskId, m)
      else n.delete(taskId)
      return n
    })
  }, [])

  // The one point that ends a move, whatever its outcome: once the move has
  // an answer (``sendMove`` never rejects) the pending target and the busy
  // flag are dropped, so the select goes back to the state the task is in
  // (it is controlled by the task) and is enabled again; a refusal of either
  // kind is written beside the control. The reread is part of settling the
  // move: one that throws is said beside the control on a line of its own,
  // since the move's outcome is known and only the view is out of date, and
  // it never escapes as a rejection.
  const settle = useCallback(
    async (task: MovableTask, toId: string, request: () => Promise<MoveAnswer>): Promise<boolean> => {
      const seq = (latest.current.get(task.id) ?? 0) + 1
      latest.current.set(task.id, seq)
      const isLatest = () => latest.current.get(task.id) === seq
      put(task.id, { pending: graph.stateById.get(toId), busy: true })
      const outcome = await sendMove(request)
      const ended: MoveState | null = outcome.ok ? null : { error: outcome.refusal }
      if (isLatest()) put(task.id, ended)
      let reread = true
      try {
        await onMoved(task.id)
      } catch {
        reread = false
      }
      if (!reread && isLatest()) put(task.id, { ...ended, rereadFailed: true })
      return outcome.ok
    },
    [graph, onMoved, put],
  )

  const submit = useCallback(
    (task: MovableTask, toId: string, evidence: Evidence): Promise<boolean> =>
      settle(task, toId, async () => {
        const { error, response } = await api.POST('/tasks/{task_id}/state', {
          params: { header: workspaceHeader(), path: { task_id: task.id } },
          body: { expected_version: task.version, state_id: toId, ...evidence },
        })
        return { error, status: response.status }
      }),
    [settle],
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

  // One request: the server records the decision and the close together or
  // neither, so a refused close leaves no decision.
  const decideAndClose = useCallback(
    (task: MovableTask, toId: string, reason: string): Promise<boolean> =>
      settle(task, toId, () =>
        decideAndCloseOnServer(
          [{ task_id: task.id, expected_version: task.version, state_id: toId }],
          reason,
        ),
      ),
    [settle],
  )

  const get = useCallback((taskId: string) => moves.get(taskId) ?? {}, [moves])
  const cancel = useCallback((taskId: string) => put(taskId, null), [put])
  return { get, choose, submit, decideAndClose, cancel }
}
