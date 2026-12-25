import { useCallback, useEffect, useMemo, useState } from 'react'
import { Link } from 'react-router-dom'
import { useTranslation } from 'react-i18next'

import { api, errMessage, workspaceHeader } from '../api/client'
import { useWorkflowStates } from '../lib/useWorkflowStates'
import type { components } from '../shared'
import { EndedWaits } from './EndedWaits'
import { NotePickList } from './NotePickList'
import { TaskPickList } from './TaskPickList'
import type { EndedWait } from './useEndWait'
import { WaitWhy } from './Waits'

// One way to connect two things, notes or tasks (ADR-0077).
//
// The same panel on a note and on a task. Every connection the item has,
// from every mechanism (typed links, related tasks, subtasks, dependencies,
// mentions written in a body). Each row starts with its relation in words,
// seen from this item: "Comes from X", "Gave rise to X". It stood in a heading
// over each group, and a note with 171 connections had 106 rows under one
// heading, none of which said what it was (task 269b5e10).
//
// A typed connection is a row, with its own Disconnect. A mention is a fact
// about the text, so of an item already connected it is a mark on that row,
// and of any other item one row, also when the two mention each other. One
// Connect: pick the relation in words, then the note or task. The relations
// offered are the ones the server lists for this kind of item and this
// caller's permissions, so nothing on the screen is refused.

type ItemKind = components['schemas']['ItemKind']
type Connection = components['schemas']['ConnectionOut']
type Choice = components['schemas']['ConnectionChoice']
type Task = components['schemas']['TaskOut']
type Tag = components['schemas']['TagOut']

// The two a person sets: both keep the waiting task from starting. FF and SF
// bind planned dates and hold no start, so offered as a wait they would read
// as one that does nothing; set by an agent, they are shown for what they do
// (docs/adr/0129).
const DEP_TYPES = ['FS', 'SS'] as const

/** Who waits: `out`, the task the page is on; `in`, the other one. */
const sideOf = (c: { direction: string }) => (c.direction === 'in' ? 'in' : 'out')

function choiceKey(c: Choice): string {
  return `${c.relation}:${c.direction}:${c.other_kind}`
}

type MentionWay = 'out' | 'in' | 'both'

type Rows = {
  typed: { c: Connection; mention: MentionWay | null }[]
  mentions: { c: Connection; way: MentionWay }[]
}

/** One row per typed connection, and one per item that only a mention
 *  connects. The server's order is kept. */
function toRows(items: Connection[]): Rows {
  const itemKey = (c: Connection) => `${c.other_kind}:${c.other_id}`
  const ways = new Map<string, MentionWay>()
  for (const c of items) {
    if (c.relation !== 'mentions') continue
    const way = c.direction === 'in' ? 'in' : 'out'
    const had = ways.get(itemKey(c))
    ways.set(itemKey(c), had && had !== way ? 'both' : way)
  }
  const rows: Rows = { typed: [], mentions: [] }
  const said = new Set<string>()
  // Typed first: a mark goes on the item's first typed row, wherever its
  // mention stood in the list.
  for (const c of items) {
    if (c.relation === 'mentions') continue
    const k = itemKey(c)
    rows.typed.push({ c, mention: said.has(k) ? null : (ways.get(k) ?? null) })
    said.add(k)
  }
  for (const c of items) {
    const k = itemKey(c)
    const way = ways.get(k)
    if (c.relation !== 'mentions' || !way || said.has(k)) continue
    rows.mentions.push({ c, way })
    said.add(k)
  }
  return rows
}

function OtherItem({ c }: { c: Connection }) {
  const { t } = useTranslation()
  return (
    <span>
      <span className="muted">{t(`itemConnections.kind.${c.other_kind}`)}</span>{' '}
      <Link to={c.other_kind === 'note' ? `/notes/${c.other_id}` : `/tasks/${c.other_id}`}>
        {c.other_title || t('itemConnections.untitled')}
      </Link>
    </span>
  )
}

export function ConnectionsPanel({
  kind,
  id,
  readAgain,
  onChanged,
  endWait,
  putBack,
}: {
  kind: ItemKind
  id: string
  /** Read the connections again when this changes: the page ended or put
   *  back a wait outside the panel. */
  readAgain?: number
  /** A connection changed here, so the page around may read stale. */
  onChanged?: () => void
  /** End a wait: the page's one gesture (``useEndWait``), shared so that the
   *  undo of each wait ended on the page stands beside the others. Only a
   *  task has waits. */
  endWait?: (w: EndedWait) => void
  /** Put back a wait ended on this task: the page's gesture, beside the
   *  list of them. Only a task has waits. */
  putBack?: (e: components['schemas']['Ended']) => void
}) {
  const { t } = useTranslation()
  const [items, setItems] = useState<Connection[]>([])
  const [choices, setChoices] = useState<Choice[]>([])
  const [loaded, setLoaded] = useState(false)
  // Each read of the connections reads the ended waits too: whatever
  // changed one may have changed the other.
  const [reads, setReads] = useState(0)
  const [err, setErr] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const [adding, setAdding] = useState<string>('')
  const [depType, setDepType] = useState<(typeof DEP_TYPES)[number]>('FS')
  const [lag, setLag] = useState('0')
  const [reason, setReason] = useState('')
  const [picked, setPicked] = useState<string | null>(null)
  const [tasks, setTasks] = useState<Task[]>([])
  const [tags, setTags] = useState<Tag[]>([])
  const wfStates = useWorkflowStates()

  const load = useCallback(async () => {
    const { data, error } = await api.GET('/connections', {
      params: { header: workspaceHeader(), query: { this_kind: kind, this_id: id } },
    })
    if (error) {
      setErr(errMessage(error))
    } else {
      setErr(null)
      setItems(data?.items ?? [])
      setChoices(data?.choices ?? [])
    }
    setLoaded(true)
    setReads((n) => n + 1)
  }, [kind, id])

  useEffect(() => {
    let active = true
    void (async () => {
      if (active) await load()
    })()
    return () => {
      active = false
    }
  }, [load, readAgain])

  const changed = useCallback(async () => {
    await load()
    onChanged?.()
  }, [load, onChanged])

  const choice = choices.find((c) => choiceKey(c) === adding) ?? null

  // The task picker lists tasks, so it needs them; read only once someone
  // chooses a relation to a task.
  useEffect(() => {
    if (!choice || choice.other_kind !== 'task' || tasks.length > 0) return
    let active = true
    void (async () => {
      const [tk, tg] = await Promise.all([
        api.GET('/tasks', { params: { header: workspaceHeader() } }),
        api.GET('/tags', { params: { header: workspaceHeader() } }),
      ])
      if (!active) return
      if (tk.data) setTasks(tk.data)
      if (tg.data) setTags(tg.data)
    })()
    return () => {
      active = false
    }
  }, [choice, tasks.length])

  const rows = useMemo(() => toRows(items), [items])

  // Already connected by the relation being added, in either direction. A
  // mention does not count: what a text names is the likeliest thing to
  // connect, and any other relation can stand beside this one.
  const taken = useMemo(
    () =>
      new Set(items.filter((c) => c.relation === choice?.relation).map((c) => c.other_id)),
    [items, choice?.relation],
  )

  async function connect(otherId: string) {
    if (!choice) return
    setBusy(true)
    setErr(null)
    const { error } = await api.POST('/connections/connect', {
      params: { header: workspaceHeader() },
      body: {
        this_kind: kind,
        this_id: id,
        relation: choice.relation,
        direction: choice.direction,
        that_kind: choice.other_kind,
        that_id: otherId,
        dependency_type: choice.relation === 'depends_on' ? depType : null,
        lag_minutes: choice.relation === 'depends_on' ? Number(lag) || 0 : null,
        reason: choice.relation === 'depends_on' ? reason.trim() : null,
      },
    })
    setBusy(false)
    if (error) {
      setErr(errMessage(error))
      return
    }
    setAdding('')
    setPicked(null)
    setReason('')
    await changed()
  }

  async function disconnect(c: Connection) {
    setBusy(true)
    setErr(null)
    const { error } = await api.POST('/connections/disconnect', {
      params: { header: workspaceHeader() },
      body: { this_kind: kind, this_id: id, handle: c.handle, that_kind: c.other_kind },
    })
    setBusy(false)
    if (error) {
      setErr(errMessage(error))
      return
    }
    await changed()
  }

  return (
    <section className="connections" aria-labelledby={`conn-${id}`}>
      <h2 id={`conn-${id}`} className="connections__title">
        {t('itemConnections.title')}
      </h2>
      {err && <p className="error">{err}</p>}
      {!loaded ? (
        <p className="hint">{t('common.loading')}</p>
      ) : items.length === 0 ? (
        <p className="hint">{t(`itemConnections.empty.${kind}`)}</p>
      ) : (
        <>
          {rows.typed.length > 0 && (
            <ul className="connections__list connections__group">
              {rows.typed.map(({ c, mention }) => (
                <li
                  key={c.handle}
                  className={`connections__row${c.wait ? ' connections__row--wait' : ''}`}
                >
                  <span className="connections__relation">
                    {t(`itemConnections.relation.${kind}.${c.relation}.${c.direction}`)}
                  </span>
                  <div className="connections__body">
                    <OtherItem c={c} />
                    {c.wait && (
                      <span className="muted">
                        {t(`itemConnections.depType.${sideOf(c)}.${c.wait.type}`)}
                        {c.wait.lag_working_minutes
                          ? ` · ${t('itemConnections.lag', { minutes: c.wait.lag_working_minutes })}`
                          : ''}
                        {c.wait.holding &&
                          ` · ${t(`itemConnections.holding.${sideOf(c)}`)}`}
                      </span>
                    )}
                    {c.wait && <WaitWhy wait={c.wait} />}
                    {mention && (
                      <span className="hint">{t(`itemConnections.alsoMentioned.${mention}`)}</span>
                    )}
                    {!c.wait && !c.removable && (
                      <span className="hint">{t('itemConnections.promotionFixed')}</span>
                    )}
                  </div>
                  {c.wait ? (
                    <button
                      type="button"
                      className="btn--ghost btn--sm"
                      disabled={busy || !endWait}
                      onClick={() => c.wait && endWait?.(c.wait)}
                    >
                      {t(c.direction === 'in' ? 'waits.endIn' : 'waits.end')}
                    </button>
                  ) : c.removable ? (
                    <button
                      type="button"
                      className="btn--ghost btn--sm"
                      disabled={busy}
                      onClick={() => void disconnect(c)}
                    >
                      {t('itemConnections.disconnect')}
                    </button>
                  ) : null}
                </li>
              ))}
            </ul>
          )}
          {rows.mentions.length > 0 && (
            <div className="connections__group">
              <h3 className="connections__grouphead">{t('itemConnections.mentionsTitle')}</h3>
              <p className="hint">{t('itemConnections.mentionsHint')}</p>
              <ul className="connections__list">
                {rows.mentions.map(({ c, way }) => (
                  <li key={c.handle} className="connections__row">
                    <span className="connections__relation connections__relation--mention">
                      {t(`itemConnections.relation.${kind}.mentions.${way}`)}
                    </span>
                    <div className="connections__body">
                      <OtherItem c={c} />
                    </div>
                  </li>
                ))}
              </ul>
            </div>
          )}
        </>
      )}

      {kind === 'task' && putBack && (
        <EndedWaits taskId={id} readAgain={reads} askBack={putBack} />
      )}

      {choices.length > 0 && (
        <div className="connections__add">
          <label className="connections__addrow">
            <span>{t('itemConnections.connect')}</span>
            <select value={adding} onChange={(e) => {
                setAdding(e.target.value)
                setPicked(null)
              }}>
              <option value="">{t('itemConnections.choose')}</option>
              {choices.map((c) => (
                <option key={choiceKey(c)} value={choiceKey(c)}>
                  {t(`itemConnections.choice.${kind}.${c.relation}.${c.direction}.${c.other_kind}`)}
                </option>
              ))}
            </select>
          </label>
          {choice?.relation === 'depends_on' && (
            <div className="connections__addrow">
              <label>
                <span>{t('itemConnections.depTypeLabel')}</span>
                <select
                  value={depType}
                  onChange={(e) => setDepType(e.target.value as (typeof DEP_TYPES)[number])}
                >
                  {DEP_TYPES.map((d) => (
                    <option key={d} value={d}>
                      {t(`itemConnections.depType.${sideOf(choice)}.${d}`)}
                    </option>
                  ))}
                </select>
              </label>
              <label>
                <span>{t('itemConnections.lagLabel')}</span>
                <input
                  type="number"
                  step={15}
                  value={lag}
                  onChange={(e) => setLag(e.target.value)}
                  className="connections__lag"
                />
              </label>
              <label className="connections__reason">
                <span>{t('waits.reasonLabel')}</span>
                <input
                  value={reason}
                  maxLength={500}
                  onChange={(e) => setReason(e.target.value)}
                />
              </label>
            </div>
          )}
          {choice && (
            <div className="connections__picker">
              {choice.other_kind === 'note' ? (
                <NotePickList
                  exclude={kind === 'note' ? [id, ...taken] : [...taken]}
                  value={null}
                  onPick={(otherId) => void connect(otherId)}
                  placeholder={t('itemConnections.pickNote')}
                />
              ) : (
                <TaskPickList
                  tasks={tasks.filter((x) => x.id !== id && !taken.has(x.id))}
                  tags={tags}
                  states={wfStates}
                  value={picked}
                  onPick={(otherId) =>
                    // A wait needs its reason too, so picking the task is
                    // not yet the act.
                    choice.relation === 'depends_on' ? setPicked(otherId) : void connect(otherId)
                  }
                  placeholder={t('itemConnections.pickTask')}
                />
              )}
            </div>
          )}
          {choice?.relation === 'depends_on' && (
            <button
              type="button"
              className="btn--sm"
              disabled={busy || !picked || !reason.trim()}
              onClick={() => picked && void connect(picked)}
            >
              {t('waits.add')}
            </button>
          )}
        </div>
      )}
    </section>
  )
}
