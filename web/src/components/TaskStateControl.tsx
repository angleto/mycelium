import { useEffect, useId, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { api, errMessage, workspaceHeader } from '../api/client'
import i18n from '../i18n'
import type { components } from '../shared'
import {
  evidenceOf,
  type MovableTask,
  type TaskMoves,
  type TransitionGraph,
} from '../lib/taskMoves'
import { fmtDateTime } from '../lib/tz'
import { TaskPickList } from './TaskPickList'

type State = components['schemas']['StateOut']
type Task = components['schemas']['TaskOut']
type Tag = components['schemas']['TagOut']
type Decision = components['schemas']['DecisionsOut']['decisions'][number]

// The one control that moves a task (task 774fed68): on the task's page, on
// a row of the list and on a card of the board. It offers the state the task
// is in and the states its workflow reaches from there, nothing else. A
// state that closes the work asking for evidence opens the field for it
// before anything moves. A refusal is written beside the select, in a live
// region, and the select shows the state the task is really in.
export function TaskStateControl({
  task,
  graph,
  moves,
  className,
}: {
  task: MovableTask
  graph: TransitionGraph
  moves: TaskMoves
  className?: string
}) {
  const { t } = useTranslation()
  const errId = useId()
  const m = moves.get(task.id)
  const next = graph.nextOf(task.state_id)
  return (
    <span className={'statemove' + (className ? ` ${className}` : '')}>
      <select
        aria-label={t('tasks.state')}
        aria-describedby={errId}
        value={m.pending?.id ?? task.state_id}
        disabled={m.busy}
        onChange={(e) => moves.choose(task, e.target.value)}
      >
        <option value={task.state_id}>{task.state}</option>
        {next.map((s) => (
          <option key={s.id} value={s.id}>
            {s.name}
          </option>
        ))}
      </select>
      {m.pending && evidenceOf(m.pending) && (
        <MoveEvidence task={task} target={m.pending} graph={graph} moves={moves} />
      )}
      <span id={errId} className={m.error ? "statemove__err err" : "statemove__err"} role="status" aria-live="polite">
        {m.error ?? ''}
      </span>
      {graph.failed && (
        <span className="statemove__err err" role="status">
          {t('taskMove.graphFailed')}
        </span>
      )}
      {m.rereadFailed && (
        <span className="statemove__err err" role="status">
          {t('taskMove.rereadFailed')}
        </span>
      )}
    </span>
  )
}

/** What a closing state asks before the task moves into it: the original a
 *  duplicate names, or the person's decision a ``wontfix`` cites. */
export function MoveEvidence({
  task,
  target,
  graph,
  moves,
}: {
  task: MovableTask
  target: State
  graph: TransitionGraph
  moves: TaskMoves
}) {
  const { t } = useTranslation()
  const kind = evidenceOf(target)
  const busy = moves.get(task.id).busy
  return (
    <div
      className="statemove__evidence"
      role="group"
      aria-label={t('taskMove.evidenceFor', { state: target.name })}
    >
      {kind === 'duplicate_of' ? (
        <DuplicateOf task={task} target={target} graph={graph} moves={moves} busy={busy} />
      ) : (
        <DecisionFor task={task} target={target} moves={moves} busy={busy} />
      )}
      <button type="button" className="btn--sm btn--ghost" onClick={() => moves.cancel(task.id)}>
        {t('common.cancel')}
      </button>
    </div>
  )
}

function DuplicateOf({
  task,
  target,
  graph,
  moves,
  busy,
}: {
  task: MovableTask
  target: State
  graph: TransitionGraph
  moves: TaskMoves
  busy?: boolean
}) {
  const { t } = useTranslation()
  const [tasks, setTasks] = useState<Task[]>([])
  const [tags, setTags] = useState<Tag[]>([])
  const [loadErr, setLoadErr] = useState<string | null>(null)
  const [pick, setPick] = useState<string | null>(null)

  useEffect(() => {
    let live = true
    void (async () => {
      let tk, tg
      // A load that throws (the network is down) is said in the field it
      // fills, never an unhandled rejection.
      try {
        ;[tk, tg] = await Promise.all([
          api.GET('/tasks', { params: { header: workspaceHeader() } }),
          api.GET('/tags', { params: { header: workspaceHeader() } }),
        ])
      } catch {
        if (live) setLoadErr(i18n.t('error.network'))
        return
      }
      if (!live) return
      if (tk.error) setLoadErr(errMessage(tk.error))
      // The original holds the work, so it is never the task itself.
      else if (tk.data) setTasks(tk.data.filter((x) => x.id !== task.id))
      if (tg.data) setTags(tg.data)
    })()
    return () => {
      live = false
    }
  }, [task.id])

  return (
    <>
      <p className="hint">{t('taskMove.duplicateHint')}</p>
      {loadErr && <p className="err">{loadErr}</p>}
      <TaskPickList
        tasks={tasks}
        tags={tags}
        states={[...graph.stateById.values()]}
        value={pick}
        onPick={setPick}
        placeholder={t('taskMove.duplicateSearch')}
      />
      <button
        type="button"
        className="btn--sm"
        disabled={busy || !pick}
        onClick={() => pick && void moves.submit(task, target.id, { duplicate_of: pick })}
      >
        {t('taskMove.closeAsDuplicate', { state: target.name })}
      </button>
    </>
  )
}

function DecisionFor({
  task,
  target,
  moves,
  busy,
}: {
  task: MovableTask
  target: State
  moves: TaskMoves
  busy?: boolean
}) {
  const { t } = useTranslation()
  const [rows, setRows] = useState<Decision[]>([])
  const [loadErr, setLoadErr] = useState<string | null>(null)
  const [reason, setReason] = useState('')

  useEffect(() => {
    let live = true
    void (async () => {
      let got
      try {
        got = await api.GET('/tasks/decisions', {
          params: { header: workspaceHeader(), query: { task_id: task.id } },
        })
      } catch {
        if (live) setLoadErr(i18n.t('error.network'))
        return
      }
      if (!live) return
      if (got.error) setLoadErr(errMessage(got.error))
      else if (got.data) setRows(got.data.decisions)
    })()
    return () => {
      live = false
    }
  }, [task.id])

  // Only a decision the server would take: not revoked, and taken in the
  // round the task is in now (a reopen retires what an earlier one covered).
  const usable = rows.filter(
    (d) => d.kind === 'wontfix' && !d.revoked_at && d.of_current_round === true,
  )

  return (
    <>
      {loadErr && <p className="err">{loadErr}</p>}
      {usable.length > 0 && (
        <ul className="statemove__decisions">
          {usable.map((d) => (
            <li key={d.id}>
              <span>
                {fmtDateTime(d.created_at)} · {d.reason}
              </span>{' '}
              <button
                type="button"
                className="btn--sm"
                disabled={busy}
                onClick={() => void moves.submit(task, target.id, { decision_id: d.id })}
              >
                {t('taskMove.closeCiting', { state: target.name })}
              </button>
            </li>
          ))}
        </ul>
      )}
      <label className="statemove__reason">
        {t('taskMove.decideReason')}
        <textarea
          rows={2}
          value={reason}
          placeholder={t('decision.reasonHint')}
          onChange={(e) => setReason(e.target.value)}
        />
      </label>
      <button
        type="button"
        className="btn--sm"
        disabled={busy || reason.trim() === ''}
        onClick={() => void moves.decideAndClose(task, target.id, reason)}
      >
        {t('taskMove.decideAndClose', { state: target.name })}
      </button>
    </>
  )
}
