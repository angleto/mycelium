import { useState, type DragEvent } from 'react'
import { SearchSnippet } from './SearchSnippet'
import { Link } from 'react-router-dom'
import { useTranslation } from 'react-i18next'
import { PriorityChip } from './PriorityChip'
import { TagChip } from './TagChip'
import { IdentityBadge } from './IdentityBadge'
import { LeaseBadge } from './LeaseBadge'
import { WaitBadge } from './Waits'
import { TaskQuickActions } from './TaskQuickActions'
import type { Possession, components } from '../shared'
import { formatDueDate } from '../lib/time'
import type { TaskMoves, TransitionGraph } from '../lib/taskMoves'
import { TaskStateControl } from './TaskStateControl'
import { fmtDateTime } from '../lib/tz'
import { formatDate } from '../lib/formatDate'

type Task = components['schemas']['TaskOut']
type State = components['schemas']['StateOut']

// Kanban board for the Tasks view. Columns map to workflow states in
// their canonical order (workflow_states.position, mirrored by the order
// the API returns). Within each column tasks are sorted by priority
// ASC — smaller priority number means higher rank (1 = critical), so
// the most important card sits on top.
//
// Drag-and-drop changes a task's state, and so does the state control on
// each card, which is the keyboard's way and the one place a card says why
// a move was refused (task 774fed68). The task's own workflow is honoured
// (``graph``): a column its state does not reach takes no drop, and no API
// call is made. A drop into a closing state that asks for evidence (the
// original of a duplicate, a person's decision) opens the field for it on
// the card instead of moving. Touch DnD is best-effort (HTML5 dnd works on
// iOS/Android browsers but is jittery — mobile users default to the list
// view, so this surface is desktop-first).
export function TaskKanban({
  tasks,
  states,
  graph,
  moves,
  possessions,
  snippets,
}: {
  tasks: Task[]
  states: State[]
  graph: TransitionGraph
  moves: TaskMoves
  // Who holds each card, indexed by task. Optional so the board stays
  // renderable before the possessions arrive: a card with no entry is a
  // card nobody holds, which is also the answer while the request is in
  // flight, and it is the honest one -- the alternative is a spinner on
  // every card for a fact that is usually "free".
  possessions?: Map<string, Possession>
  // The comment that found each card in the current search, by task
  // (docs/adr/0120). Absent outside a search.
  snippets?: Map<string, string>
}) {
  const { t } = useTranslation()
  const [draggingId, setDraggingId] = useState<string | null>(null)
  const [hoverColumn, setHoverColumn] = useState<string | null>(null)

  const byState = new Map<string, Task[]>()
  for (const s of states) byState.set(s.id, [])
  for (const tk of tasks) {
    const bucket = byState.get(tk.state_id)
    if (bucket) bucket.push(tk)
  }
  // Priority ASC = smallest first (1 = highest). null priority sinks to
  // the bottom so an un-prioritised card never crowds the top.
  for (const bucket of byState.values()) {
    bucket.sort((a, b) => {
      const pa = a.priority ?? Number.POSITIVE_INFINITY
      const pb = b.priority ?? Number.POSITIVE_INFINITY
      if (pa !== pb) return pa - pb
      // Tie-break: due date ascending (sooner first), then title.
      if (a.due_date && b.due_date && a.due_date !== b.due_date) {
        return a.due_date < b.due_date ? -1 : 1
      }
      if (!!a.due_date !== !!b.due_date) return a.due_date ? -1 : 1
      return a.title.localeCompare(b.title)
    })
  }

  function onCardDragStart(e: DragEvent<HTMLLIElement>, id: string): void {
    setDraggingId(id)
    e.dataTransfer.effectAllowed = 'move'
    e.dataTransfer.setData('text/plain', id)
  }

  function onCardDragEnd(): void {
    setDraggingId(null)
    setHoverColumn(null)
  }

  function isLegalDrop(taskId: string, toStateId: string): boolean {
    const tk = tasks.find((x) => x.id === taskId)
    if (!tk) return false
    if (tk.state_id === toStateId) return false
    return graph.nextOf(tk.state_id).some((s) => s.id === toStateId)
  }

  function onColDragOver(e: DragEvent<HTMLDivElement>, stateId: string): void {
    if (!draggingId) return
    if (!isLegalDrop(draggingId, stateId)) return
    e.preventDefault()
    e.dataTransfer.dropEffect = 'move'
    if (hoverColumn !== stateId) setHoverColumn(stateId)
  }

  function onColDragLeave(stateId: string): void {
    if (hoverColumn === stateId) setHoverColumn(null)
  }

  async function onColDrop(
    e: DragEvent<HTMLDivElement>,
    stateId: string,
  ): Promise<void> {
    e.preventDefault()
    const id = e.dataTransfer.getData('text/plain') || draggingId
    setDraggingId(null)
    setHoverColumn(null)
    if (!id) return
    const tk = tasks.find((x) => x.id === id)
    if (!tk) return
    if (tk.state_id === stateId) return
    if (!isLegalDrop(tk.id, stateId)) return
    moves.choose(tk, stateId)
  }

  if (states.length === 0) {
    return <p className="hint">{t('tasks.kanbanEmpty')}</p>
  }

  return (
    <div className="kanban" role="list">
      {states.map((s) => {
        const cards = byState.get(s.id) ?? []
        const dropOk = draggingId != null && isLegalDrop(draggingId, s.id)
        const cls =
          'kanban__col' +
          (hoverColumn === s.id ? ' kanban__col--hover' : '') +
          (draggingId && !dropOk && draggingId !== '' && !cards.some((c) => c.id === draggingId)
            ? ' kanban__col--reject'
            : '') +
          (s.is_terminal ? ' kanban__col--terminal' : '') +
          (s.is_initial ? ' kanban__col--initial' : '')
        return (
          <div
            key={s.id}
            className={cls}
            role="listitem"
            onDragOver={(e) => onColDragOver(e, s.id)}
            onDragLeave={() => onColDragLeave(s.id)}
            onDrop={(e) => void onColDrop(e, s.id)}
          >
            <header className="kanban__head">
              <span className="kanban__name">{s.name}</span>
              <span className="kanban__count">{cards.length}</span>
            </header>
            <ul className="kanban__cards">
              {cards.map((tk) => {
                const score = tk.importance * tk.urgency
                return (
                  <li
                    key={tk.id}
                    className={
                      'kanban__card' +
                      (draggingId === tk.id ? ' kanban__card--dragging' : '')
                    }
                    draggable
                    onDragStart={(e) => onCardDragStart(e, tk.id)}
                    onDragEnd={onCardDragEnd}
                  >
                    {/* Title first: it is what a column is scanned for. The
                        status (taken, priority, when) and the tags follow it,
                        and who it belongs to sits in the footer beside the
                        controls -- context, not the headline. draggable={false}
                        on the Link so the browser starts the LI's HTML5 drag
                        instead of the anchor's own (which carries only the
                        href and never fires the column's drop). */}
                    <Link
                      to={`/tasks/${tk.id}`}
                      className="kanban__title"
                      draggable={false}
                    >
                      {tk.title}
                    </Link>
                    {snippets?.get(tk.id) && (
                      <SearchSnippet className="kanban__snippet" snippet={snippets.get(tk.id)!} />
                    )}
                    <div className="kanban__meta">
                      {/* First in the meta row, i.e. directly under the
                          title and in the same slot the list uses: on a
                          column being scanned for work to pick up, "is
                          it taken" is the first question. */}
                      <WaitBadge holds={tk.held_back_by} />
                      <LeaseBadge possession={possessions?.get(tk.id)} />
                      <PriorityChip priority={tk.priority} score={score} />
                      {tk.start_at && tk.duration_minutes ? (
                        <span
                          className="muted"
                          title={t('tasks.eventTitle', {
                            when: fmtDateTime(tk.start_at),
                            minutes: tk.duration_minutes,
                          })}
                        >
                          🕒{' '}
                          {formatDate(tk.start_at, {
                            month: 'short',
                            day: '2-digit',
                            hour: '2-digit',
                            minute: '2-digit',
                          })}
                          {' · '}
                          {tk.duration_minutes}m
                        </span>
                      ) : tk.due_date ? (
                        <span className="muted" title={t('tasks.due')}>
                          📅 {formatDueDate(tk.due_date)}
                        </span>
                      ) : null}
                    </div>
                    {tk.tags && tk.tags.length > 0 && (
                      <div className="kanban__tags">
                        {tk.tags.map((g) => (
                          <TagChip
                            key={g.id}
                            name={g.name}
                            color={g.color}
                            kind={g.kind}
                          />
                        ))}
                      </div>
                    )}
                    <div className="kanban__foot">
                      <span className="kanban__who">
                        {tk.assignee_kind ? (
                          <IdentityBadge
                            kind={tk.assignee_kind}
                            handle={tk.assignee_handle ?? null}
                          />
                        ) : tk.created_by_kind === 'ai_assistant' ||
                          tk.created_by_kind === 'mcp_token' ? (
                          <IdentityBadge
                            kind={tk.created_by_kind}
                            handle={tk.created_by_handle ?? null}
                            label={tk.created_by_label ?? null}
                            title={t('tasks.aiCreatedTitle', {
                              handle:
                                tk.created_by_label ??
                                tk.created_by_handle ??
                                '',
                            })}
                          />
                        ) : tk.executor_kind === 'llm_agent' ? (
                          <span
                            className="aibadge"
                            title={t('tasks.aiTitle')}
                          >
                            {t('tasks.aiBadge')}
                          </span>
                        ) : null}
                      </span>
                      {/* The wrapper stops mousedown/click from bubbling into
                          the LI's dragstart heuristic. */}
                      <div
                        className="kanban__card-actions"
                        onMouseDown={(e) => e.stopPropagation()}
                        onClick={(e) => e.stopPropagation()}
                      >
                        <TaskQuickActions id={tk.id} tags={tk.tags} />
                      </div>
                    </div>
                    {/* Kept off the drag: a select or a field inside a
                        draggable card would start the card's drag. */}
                    <div
                      className="kanban__move"
                      onMouseDown={(e) => e.stopPropagation()}
                      onClick={(e) => e.stopPropagation()}
                    >
                      <TaskStateControl task={tk} graph={graph} moves={moves} />
                    </div>
                  </li>
                )
              })}
              {cards.length === 0 && (
                <li className="kanban__empty">{t('tasks.kanbanColEmpty')}</li>
              )}
            </ul>
          </div>
        )
      })}
    </div>
  )
}
