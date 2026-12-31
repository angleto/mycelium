import { useCallback, useEffect, useMemo, useRef, useState, type FormEvent } from 'react'
import { createPortal } from 'react-dom'
import { useTranslation } from 'react-i18next'
import { api, authFetch, errMessage, workspaceHeader } from '../api/client'
import { takeSeed } from '../lib/open'
import { rememberSimilar } from '../lib/similar'
import { SimilarExisting } from '../components/SimilarExisting'
import { useTaskMoves, useTransitionGraph } from '../lib/taskMoves'
import { TaskStateControl } from '../components/TaskStateControl'
import { AnnotationsPanel } from '../components/AnnotationsPanel'
import { RefreshHint } from '../components/RefreshHint'
import { RichEditor, type AnnotationViewHandle } from '../components/RichEditor'
import { toAnchors, useAnnotations } from '../lib/useAnnotations'
import { useStaleWatch } from '../lib/useStaleWatch'
import { AssigneePicker } from '../components/AssigneePicker'
import { OwnerPicker } from '../components/OwnerPicker'
import { ParticipantsSection } from '../components/ParticipantsSection'
import { TaskHold } from '../components/TaskHold'
import { TagPicker } from '../components/TagPicker'
import { PriorityChip } from '../components/PriorityChip'
import { IdentityBadge } from '../components/IdentityBadge'
import { ScaleSelect } from '../components/ScaleSelect'
import { Attachments } from '../components/Attachments'
import { AgentRunPanel } from '../components/AgentRunPanel'
import { ChecklistPanel } from '../components/ChecklistPanel'
import { CoordinationPanel } from '../components/CoordinationPanel'
import { GardenSuggestionsPanel } from '../components/GardenSuggestionsPanel'
import { ConnectionsPanel } from '../components/ConnectionsPanel'
import { DecidedNotice } from '../components/DecidedNotice'
import { useEndWait } from '../components/useEndWait'
import { WaitNotice } from '../components/Waits'
import { WrittenBacklinksPanel } from '../components/WrittenBacklinksPanel'
import { RevisionsPanel } from '../components/RevisionsPanel'
import { TaskTimer } from '../components/TaskTimer'
import { TaskChecks } from '../components/TaskChecks'
import { TaskDecisions, TaskEscalation } from '../components/TaskEscalation'
import { CopyIdButton } from '../components/CopyIdButton'
import { FocusHereButton } from '../components/FocusHereButton'
import { PinButton } from '../components/PinButton'
import { MoreMenu } from '../components/MoreMenu'
import { formatHours } from '../lib/estimate'
import { useEditSession } from '../lib/useEditSession'
import { useUnsavedGuard } from '../lib/unsavedGuard'
import { useMediaQuery, MOBILE_QUERY } from '../lib/useMediaQuery'
import { pushRecent } from '../lib/recents'

import { usePossession } from '../lib/usePossessions'
import type { components } from '../shared'

type Task = components['schemas']['TaskOut']
type Tag = components['schemas']['TagOut']
type Project = components['schemas']['ProjectOut']
type Lease = components['schemas']['LeaseOut']

// Stable signature of an annotation set: id + version + status +
// soft-delete flag, sorted so member order never matters. Powers the
// focus-staleness probe — out-of-band comments / suggestions (e.g. added
// by an MCP tool) don't bump the task version, so the description
// annotations are checked separately.
function annoSig(
  rows: {
    id: string
    version: number
    status: string
    deleted_at?: string | null
  }[],
): string {
  return rows
    .map((r) => `${r.id}:${r.version}:${r.status}:${r.deleted_at ? 1 : 0}`)
    .sort()
    .join(',')
}

// Task detail with optimistic concurrency: edits send expected_version;
// a stale write yields 409 and we reload the canonical task.
//
// It is a ROUTE and a WIDGET, which is why the id is a prop with the route
// param as its fallback. Opening a task over a list is the same screen, not
// a smaller rendering of it: a second, read-only imitation was written once
// (a peek dialog with its own markdown view and its own checkbox list) and
// what it actually delivered was a different typography, no annotations, no
// mention chips and no way to change anything -- a surface that looked like
// the task and was not it. One component, two mounts.
//
// The screen of a task. It is always a dialog over a page (ADR-0099,
// components/EntityDialogs.tsx): there is no task page any more, so there
// is no back link. The gestures that leave the task -- archive, delete, new
// child, new linked note -- call ``leave(to)``: the host closes the dialog,
// or puts the task or note `to` names in its place.
function PropsGroup({
  title,
  initiallyOpen,
  children,
}: {
  title: string
  initiallyOpen: boolean
  children: React.ReactNode
}) {
  const [toggled, setToggled] = useState<boolean | null>(null)
  const isOpen = toggled ?? initiallyOpen
  return (
    <details
      className="props-group"
      open={isOpen}
      onToggle={(e) => setToggled(e.currentTarget.open)}
    >
      <summary className="props-group__summary">{title}</summary>
      <div className="props-group__body">{children}</div>
    </details>
  )
}

export function TaskDetailRoute({
  id,
  onLeave: leave,
  inDialog = false,
  headSlot = null,
}: {
  id: string
  onLeave: (to: string) => void
  /** Rendered inside EntityDialogs, whose title bar already copies the ID. */
  inDialog?: boolean
  /** Optional portal slot in the dialog nav bar so state/priority/actions never scroll away. */
  headSlot?: HTMLElement | null
}) {
  const { t } = useTranslation()
  // Annotations on the task description (its work diary + review). One
  // shared fetch feeds both the inline editor decorations and the panel.
  const {
    rows: descAnnotations,
    reload: reloadDescAnnotations,
    error: descAnnoError,
  } = useAnnotations('task_description', id)
  const descAnchors = useMemo(() => toAnchors(descAnnotations), [descAnnotations])
  // Shared with the AnnotationsPanel below so its "go to text" button can
  // scroll the description editor to an annotation's anchored passage.
  const descViewRef = useRef<AnnotationViewHandle>(null)
  // "Add & Open" from TasksRoute hands us the freshly-created TaskOut
  // (lib/open.ts `seedTask`). We hydrate from it on the very first render
  // so the user lands on the editable surface without a GET round-trip
  // (and without exposure to the create-commit / read race that surfaced
  // "Task not found" intermittently). Taken once: a later open refetches.
  const seededTaskRef = useRef<Task | null>(takeSeed<Task>(id))
  const [task, setTask] = useState<Task | null>(null)
  // The live possession, or null when nobody holds the task
  // (ADR-0063). Null is the ordinary case and renders nothing.
  const [lease, setLease] = useState<Lease | null>(null)
  // Whether that lease still stands is a question about the clock as
  // much as about the row, and the hook re-asks it when the deadline
  // passes instead of leaving the banner to outlive the hold.
  const possession = usePossession(lease)
  const [tags, setTags] = useState<Tag[]>([])
  // /projects, not the project tags: only ProjectOut carries
  // ``client_tag_id``, which couples the two structural selects.
  const [projects, setProjects] = useState<Project[]>([])
  const [title, setTitle] = useState('')
  const [description, setDescription] = useState('')
  // Eisenhower axes are mandatory since migration 0102 (Low/Low default
  // applied at the backend). The initial render happens before ``task``
  // is loaded, hence the placeholder 4/4 here; ``apply()`` immediately
  // hydrates from the loaded TaskOut. The select is never nullable.
  const [importance, setImportance] = useState<number>(4)
  const [urgency, setUrgency] = useState<number>(4)
  const [estimate, setEstimate] = useState('')
  // Migration 0005: due_date is timestamptz, optional time-of-day.
  // The SPA splits the picker so the common "due by a calendar day"
  // workflow stays one input; setting a time is opt-in.
  // ``dueDate`` is "YYYY-MM-DD" (local), ``dueTime`` is "HH:MM" or ''.
  const [dueDate, setDueDate] = useState('')
  const [dueTime, setDueTime] = useState('')
  // Appointment editor (migration 0094, ADR-0008 addendum). The task
  // is a calendar appointment when both ``start_at`` and
  // ``duration_minutes`` are set. The block is opt-in (a toggle
  // expands it) so the majority "task with a due date" workflow stays
  // untouched.
  const [apptStartAt, setApptStartAt] = useState('')
  const [apptDuration, setApptDuration] = useState<number | ''>('')
  // '' = inherit project default, 'yes' = billable, 'no' = not.
  const [bill, setBill] = useState<'' | 'yes' | 'no'>('')
  const [estCustom, setEstCustom] = useState(false)
  const [presets, setPresets] = useState<string[]>([])
  const [allTasks, setAllTasks] = useState<Task[]>([])
  const [reminders, setReminders] = useState<
    components['schemas']['ReminderOut'][]
  >([])
  const [remOff, setRemOff] = useState('1440')
  const [remCustom, setRemCustom] = useState(false)
  // Channels for the next reminder; empty = the user's default (all enabled).
  const [remChannels, setRemChannels] = useState<string[]>([])
  const [err, setErr] = useState<string | null>(null)
  // Tag errors render inside the picker, not in the page-level banner
  // at the bottom of the body column: a rejected client/project change
  // (DomainError -> 400) has to be visible next to the control that
  // caused it, on the other side of the layout grid.
  const [tagErr, setTagErr] = useState<string | null>(null)
  // Two tabs in the task body: markdown description and checklist
  // (no modality, both always available; the user picks what to use).
  // The last picked tab is remembered per task in localStorage so that
  // reopening a checklist-driven task lands directly on its checklist.
  const tabKey = `mycelium.task.${id}.activeTab`
  const [activeTab, setActiveTab] = useState<'description' | 'checklist'>(
    () => {
      try {
        const v = localStorage.getItem(tabKey)
        if (v === 'checklist' || v === 'description') return v
      } catch {
        /* private mode / quota: fall through to default */
      }
      return 'description'
    },
  )
  useEffect(() => {
    try {
      localStorage.setItem(tabKey, activeTab)
    } catch {
      /* ignore */
    }
  }, [tabKey, activeTab])
  // Responsive: below the layout breakpoint the properties rail can't
  // sit beside the content, so it becomes a collapsible panel (closed
  // by default) above the body. On desktop it is a sticky rail with a
  // Show/Hide toggle in the nav bar, remembered across tasks.
  const isMobile = useMediaQuery(MOBILE_QUERY)
  const [propsOpen, setPropsOpen] = useState<boolean>(() => {
    try {
      const v = localStorage.getItem('mycelium.task.propsOpen')
      if (v === 'open') return true
      if (v === 'closed') return false
    } catch {
      /* private mode / quota */
    }
    try {
      return !window.matchMedia(MOBILE_QUERY).matches
    } catch {
      return true
    }
  })
  useEffect(() => {
    try {
      localStorage.setItem(
        'mycelium.task.propsOpen',
        propsOpen ? 'open' : 'closed',
      )
    } catch {
      /* ignore */
    }
  }, [propsOpen])
  // Feed the Cmd+K palette's "Recent" section. Write-only side effect:
  // it touches localStorage, never the render, so it cannot regress the
  // task view. Records the id once the task has loaded; the title is
  // asked of the API when the list is shown, never stored (lib/recents.ts).
  const recordedId = task?.id
  useEffect(() => {
    if (recordedId) pushRecent({ kind: 'task', id: recordedId })
  }, [recordedId])
  const [checklistCount, setChecklistCount] = useState<{
    done: number
    total: number
  }>({ done: 0, total: 0 })

  const apply = useCallback((tk: Task) => {
    setTask(tk)
    // Reset the autosave concurrency state to the freshly-loaded
    // canonical version: a reload after 409 must start the next
    // patch from this version, not from a stale ref.
    latestVersion.current = tk.version
    setTitle(tk.title)
    setDescription(tk.description ?? '')
    setImportance(tk.importance)
    setUrgency(tk.urgency)
    setEstimate(tk.estimate_effort_h ?? '')
    // Migration 0005: due_date is timestamptz. Split into a local
    // date + optional time; treat "end-of-day local" (= what the
    // backend stores when the user didn't pick a time) as "no time
    // specified", so the time input stays empty unless the user
    // explicitly set a different hour.
    if (tk.due_date) {
      const d = new Date(tk.due_date)
      const pad = (n: number) => String(n).padStart(2, '0')
      setDueDate(
        `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`,
      )
      const isEndOfDay =
        d.getHours() === 23 && d.getMinutes() === 59 && d.getSeconds() === 59
      setDueTime(
        isEndOfDay ? '' : `${pad(d.getHours())}:${pad(d.getMinutes())}`,
      )
    } else {
      setDueDate('')
      setDueTime('')
    }
    // Hydrate the appointment block. The datetime-local input wants
    // a naive local-tz string "YYYY-MM-DDTHH:MM"; the server returns
    // ISO UTC, convert.
    if (tk.start_at) {
      const d = new Date(tk.start_at)
      const pad = (n: number) => String(n).padStart(2, '0')
      setApptStartAt(
        `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`,
      )
    } else {
      setApptStartAt('')
    }
    setApptDuration(tk.duration_minutes ?? '')
    setBill(tk.billable == null ? '' : tk.billable ? 'yes' : 'no')
  }, [])

  // The reread after every write of this page, a move's included: it says
  // its own failure on the page rather than rejecting, so no caller (a
  // move's settle, an autosave) leaks a rejection when the network drops.
  const reload = useCallback(async () => {
    setErr(null)
    let got
    try {
      got = await api.GET('/tasks/{task_id}', {
        params: { header: workspaceHeader(), path: { task_id: id } },
      })
    } catch {
      setErr(t('taskMove.rereadFailed'))
      return
    }
    const { data, error } = got
    if (error || !data) {
      setErr(errMessage(error))
      return
    }
    apply(data)
  }, [id, apply, t])

  // Where the task may go from its state, in its own workflow, and the move
  // itself: a refusal is shown beside the select (task 774fed68).
  const graph = useTransitionGraph()
  const moves = useTaskMoves(graph, reload)

  // A wait ended or put back changes the notice above and the connections
  // below: the task is read again, and the panel with it.
  const [waitsRead, setWaitsRead] = useState(0)
  const { ask: endWait, askBack: putBack, ui: endedWaits } = useEndWait(async () => {
    setWaitsRead((n) => n + 1)
    await reload()
  })

  useEffect(() => {
    let active = true
    // Hydrate the task surface immediately from the navigation seed
    // (set by TasksRoute's "Add & Open"). The seed is the canonical
    // TaskOut the create endpoint returned, so we skip the GET on the
    // task itself — the GET sometimes raced the create commit and
    // surfaced "Task not found". Drop the ref so a later remount via
    // deep link refetches normally.
    const seed = seededTaskRef.current
    if (seed) {
      apply(seed)
      seededTaskRef.current = null
    }
    void (async () => {
      const h = workspaceHeader()
      // When we have the seed we skip the task GET; otherwise it goes
      // in the Promise.all bundle as before. Modelled with a typed
      // sentinel so the tuple shape stays stable.
      //
      // The whole bundle is wrapped below: a THROW is not an error
      // response, and `Promise.all` turns one rejection into no state
      // being set at all. Without the catch the rejection escapes the
      // effect and the screen sits on "Loading…" forever -- which is the
      // one outcome it must not have, because there is nothing on it to
      // retry with. Surfaced by mounting this screen in a dialog, where a
      // test could finally reject `fetch` and watch.
      const tkPromise = seed
        ? Promise.resolve(null)
        : api.GET('/tasks/{task_id}', {
            params: { header: h, path: { task_id: id } },
          })
      const [tk, tg, pj, all, ws, rm, ls] = await Promise.all([
        tkPromise,
        api.GET('/tags', { params: { header: h } }),
        // Archived included, as on the note detail: the payload is the
        // project -> client map behind TagPicker, not its option list.
        api.GET('/projects', {
          params: { header: h, query: { include_archived: true } },
        }),
        api.GET('/tasks', { params: { header: h } }),
        api.GET('/workspaces/me', { params: { header: h } }),
        api.GET('/tasks/{task_id}/reminders', {
          params: { header: h, path: { task_id: id } },
        }),
        // Possession (ADR-0063). Fetched with the rest rather than on a
        // failed transition, because the point is to say who holds the
        // task BEFORE somebody tries to move it: a person who learns it
        // from a refusal has already lost the edit they were making.
        api.GET('/tasks/{task_id}/leases', {
          params: { header: h, path: { task_id: id } },
        }),
      ])
      if (!active) return
      if (tk) {
        if (tk.data) apply(tk.data)
        else setErr(errMessage(tk.error))
      }
      if (ls.data) setLease(ls.data.find((l) => !l.released_at) ?? null)
      if (tg.data) setTags(tg.data)
      if (pj.data) setProjects(pj.data)
      if (all.data) setAllTasks(all.data)
      if (ws.data) setPresets(ws.data.settings?.estimate_presets ?? [])
      if (rm.data) setReminders(rm.data)
    })().catch((e: unknown) => {
      if (active) setErr(errMessage(e))
    })
    return () => {
      active = false
    }
  }, [id, apply])

  // Form submit (Enter in the title input) flushes the pending text
  // edit immediately rather than waiting for the 1s debounce. The
  // autosave path (flushText -> autosave) already carries optimistic
  // concurrency and edit-session coalescing, so there is no separate
  // save PATCH here anymore — the explicit "Save" button is gone.
  function onSave(e: FormEvent) {
    e.preventDefault()
    flushText()
  }

  async function onNewChild() {
    if (!task) return
    setErr(null)
    // Inherit the parent's structural pair BY NAME (the create door
    // checks each id's kind, so a child can't land on a mis-filed tag)
    // plus its generic facets. memory_channel tags are system
    // bookkeeping and are deliberately not carried over. Title is a
    // placeholder; the detail surface (autosave on title change) lets
    // the user rename inline.
    const parentTags = task.tags ?? []
    const inheritedTagIds = parentTags
      .filter((g) => g.kind === 'generic')
      .map((g) => g.id)
    const parentClient = parentTags.find((g) => g.kind === 'client')?.id
    const parentProject = parentTags.find((g) => g.kind === 'project')?.id
    const { data, error } = await api.POST('/tasks', {
      params: { header: workspaceHeader() },
      body: {
        title: t('tasks.newChildPlaceholder'),
        // Inherit the parent's Eisenhower axes: a child of a high-imp/
        // high-urg parent should not silently fall back to the Low/Low
        // backend default. ``priority`` is a calculated field and is
        // never an input.
        importance: task.importance,
        urgency: task.urgency,
        executor_kind: 'human',
        necessity: 'should',
        parent_task_id: task.id,
        tag_ids: inheritedTagIds,
        ...(parentClient ? { client_tag_id: parentClient } : {}),
        ...(parentProject ? { project_tag_id: parentProject } : {}),
      },
    })
    if (error || !data) {
      setErr(errMessage(error))
      return
    }
    leave(`/tasks/${data.id}`)
  }

  async function onDelete() {
    if (!task) return
    if (!window.confirm(t('tasks.confirmDelete', { title: task.title }))) return
    setErr(null)
    const { error } = await api.POST('/tasks/{task_id}/delete', {
      params: { header: workspaceHeader(), path: { task_id: id } },
      body: { expected_version: task.version },
    })
    if (error) {
      setErr(errMessage(error))
      return
    }
    leave('/tasks')
  }

  async function onArchive() {
    if (!task) return
    setErr(null)
    const { error } = await api.POST('/tasks/{task_id}/archive', {
      params: { header: workspaceHeader(), path: { task_id: id } },
      body: { expected_version: task.version },
    })
    if (error) {
      setErr(errMessage(error))
      return
    }
    leave('/tasks')
  }

  async function onRestore() {
    if (!task) return
    setErr(null)
    const { error } = await api.POST('/tasks/{task_id}/restore', {
      params: { header: workspaceHeader(), path: { task_id: id } },
      body: { expected_version: task.version },
    })
    if (error) {
      setErr(errMessage(error))
      return
    }
    await reload()
  }

  async function onUnarchive() {
    if (!task) return
    setErr(null)
    const { error } = await api.POST('/tasks/{task_id}/unarchive', {
      params: { header: workspaceHeader(), path: { task_id: id } },
      body: { expected_version: task.version },
    })
    if (error) {
      setErr(errMessage(error))
      return
    }
    await reload()
  }

  // Auto-save (no Save button) for the non-text fields: importance/
  // urgency (backend re-derives priority), estimate, due. On success
  // we replace ``task`` with the canonical TaskOut from the PATCH
  // response so server-derived fields (priority above all) stay in
  // sync without a reload() — which would clobber an unsaved
  // title/description edit by overwriting the corresponding inputs.
  //
  // Concurrency: the SPA can fire several autosaves in quick succession
  // (importance + urgency + due date in <1s, or the debounced text save
  // racing a chip click). ``task.version`` is captured by React's
  // closure at render time, so two parallel autosaves would both send
  // the same ``expected_version`` and the second would 409 (kicking
  // off a reload storm; reproduces the bug logged on task fc321e26).
  //
  // Two ingredients fix this:
  // 1. ``latestVersion`` ref tracks the freshest server-confirmed
  //    version, independent of React render timing.
  // 2. ``autosaveChain`` ref serializes autosaves through a single
  //    Promise chain — each call waits for its predecessor to resolve
  //    so they always see the freshest version when they read it.
  // Recovery-history coalescing on the SPA: a per-task editing
  // session id rides every autosave PATCH as ``X-Edit-Session-Id``.
  // The server merges consecutive PATCHes that share it into one
  // open revision. When the user navigates away (unmount) or the
  // gap exceeds 30s, the session id is sealed and a fresh one will
  // be minted on the next edit. ``editSession.seal`` also fires the
  // explicit /edit-session/seal POST so the timeline shows the
  // window closed immediately, not 60s later via the worker.
  const editSession = useEditSession((sealedId) => {
    void api.POST('/tasks/{task_id}/edit-session/seal', {
      params: { header: workspaceHeader(), path: { task_id: id } },
      body: { edit_session_id: sealedId },
    })
  })

  // ``sink`` is where this patch reports: the page-level banner by
  // default, the tag picker's own slot for a structural re-tag, whose
  // rejection has to be readable next to the select that caused it.
  async function autosave(
    patch: Record<string, unknown>,
    sink: (m: string | null) => void = setErr,
  ) {
    if (!task) return
    const run = (autosaveChain.current ?? Promise.resolve()).then(
      async () => {
        sink(null)
        const v = latestVersion.current ?? task.version
        const sessionId = editSession.touch()
        const { data, error, response } = await api.PATCH(
          '/tasks/{task_id}',
          {
            params: {
              header: { ...workspaceHeader(), 'X-Edit-Session-Id': sessionId },
              path: { task_id: id },
            },
            body: { expected_version: v, ...patch },
          },
        )
        if (response.status === 409) {
          sink(t('tasks.conflict'))
          await reload()
          return
        }
        if (error || !data) {
          sink(errMessage(error))
          return
        }
        // Update both the ref (so the next queued autosave sees the
        // fresh version immediately) and the React state (so the rest
        // of the page renders the canonical TaskOut).
        latestVersion.current = data.version
        setTask(data)
      },
    )
    autosaveChain.current = run.catch(() => undefined)
    return run
  }

  // The verifier is its own operation, not a field of the task's PATCH:
  // only a person removes a person named there (``tasks.set_verifier``).
  // Queued on the autosave chain so it is sent with the freshest version.
  async function saveVerifier(handle: string | null) {
    if (!task) return
    const run = (autosaveChain.current ?? Promise.resolve()).then(async () => {
      setErr(null)
      const v = latestVersion.current ?? task.version
      const { error, response } = await api.POST('/tasks/verifier', {
        params: { header: workspaceHeader() },
        body: {
          task_id: id,
          expected_version: v,
          ...(handle ? { verifier_handle: handle } : {}),
        },
      })
      if (response.status === 409) setErr(t('tasks.conflict'))
      else if (error) setErr(errMessage(error))
      await reload()
    })
    autosaveChain.current = run.catch(() => undefined)
    return run
  }

  // Title + description autosave: debounce 1s after the last change.
  // Skips the initial mount (no patch for unchanged values) and bails
  // if a sibling autosave already bumped the version while we were
  // typing — the optimistic-concurrency reload triggers, and the
  // debounced patch refires with the fresh version next tick.
  const lastSentText = useRef<{ title: string; description: string } | null>(
    null,
  )
  // Freshest server-confirmed version, decoupled from React render
  // closures. Seeded by ``apply()`` (initial load + reload paths) and
  // bumped by every successful autosave so the next queued autosave
  // never replays a stale ``expected_version``.
  const latestVersion = useRef<number | null>(null)
  // Single Promise chain that serializes autosaves: a click on
  // importance + a click on urgency 100ms apart resolve in order,
  // each seeing the version bump from the previous.
  const autosaveChain = useRef<Promise<void> | null>(null)
  // Flush the pending title/description edit *now*, bypassing the 1s
  // debounce. Centralises the diff so every flush path (debounce, blur,
  // Enter, tab-hide, navigation/unmount, page unload) is identical.
  // ``keepalive`` routes through a bare fetch so an in-flight PATCH
  // survives the page being torn down (beforeunload / tab hidden);
  // otherwise it goes through the serialized autosave chain.
  function flushText(keepalive = false) {
    const prev = lastSentText.current
    if (!prev || !task) return
    const curDescr = description ?? ''
    const patch: Record<string, unknown> = {}
    if (title !== prev.title) patch.title = title
    if (curDescr !== prev.description) patch.description = curDescr || null
    if (Object.keys(patch).length === 0) return
    lastSentText.current = { title, description: curDescr }
    if (keepalive) {
      const v = latestVersion.current ?? task.version
      const sessionId = editSession.current() ?? editSession.touch()
      void authFetch(`/tasks/${id}`, {
        method: 'PATCH',
        keepalive: true,
        headers: {
          'content-type': 'application/json',
          'X-Edit-Session-Id': sessionId,
        },
        body: JSON.stringify({ expected_version: v, ...patch }),
      })
    } else {
      void autosave(patch)
    }
  }
  // Keep a ref to the latest ``flushText`` closure so the mount-once
  // listeners below always flush the current draft, not a stale one.
  const flushRef = useRef(flushText)
  useEffect(() => {
    flushRef.current = flushText
  })

  useEffect(() => {
    if (!task) return
    if (lastSentText.current === null) {
      lastSentText.current = {
        title: task.title,
        description: task.description ?? '',
      }
      return
    }
    const prev = lastSentText.current
    const curDescr = description ?? ''
    if (prev.title === title && prev.description === curDescr) return
    const handle = window.setTimeout(() => flushText(), 1000)
    return () => window.clearTimeout(handle)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [title, description, task?.version])

  // Data-loss guard. The debounced flush above is cancelled on unmount
  // (its cleanup clears the timer), so an edit made <1s before leaving
  // would otherwise be dropped — the failure the manual Save button was
  // standing in for. Flush on tab-hide and page unload (keepalive, so
  // the PATCH outlives a closing page) and on unmount = SPA navigation.
  useEffect(() => {
    const onVis = () => {
      if (document.visibilityState === 'hidden') flushRef.current(true)
    }
    const onUnload = () => flushRef.current(true)
    document.addEventListener('visibilitychange', onVis)
    window.addEventListener('beforeunload', onUnload)
    return () => {
      document.removeEventListener('visibilitychange', onVis)
      window.removeEventListener('beforeunload', onUnload)
      flushRef.current()
    }
  }, [])

  // Out-of-band change detection: an MCP tool / CLI / another device can
  // write to this task while the view shows a stale snapshot (the server
  // bumps ``version`` on every write but never pushes). On tab focus we
  // re-probe: the task ``version`` covers title / description / fields,
  // and the description annotation set covers comments & suggestions
  // added out of band (those don't bump the task version). A newer
  // server state raises a non-destructive "changed elsewhere" banner; we
  // never overwrite an in-progress edit.
  const knownAnnoSig = useRef('')
  useEffect(() => {
    knownAnnoSig.current = annoSig(descAnnotations)
  }, [descAnnotations])

  const taskStaleProbe = useCallback(async (): Promise<boolean> => {
    const { data, error } = await api.GET('/tasks/{task_id}', {
      params: { header: workspaceHeader(), path: { task_id: id } },
    })
    if (error || !data) return false
    if (latestVersion.current !== null && data.version !== latestVersion.current)
      return true
    const qs = new URLSearchParams({
      doc_kind: 'task_description',
      doc_id: id,
      include_resolved: 'true',
    })
    const ares = await authFetch(`/annotations?${qs.toString()}`)
    if (!ares.ok) return false
    const rows = (await ares.json()) as {
      id: string
      version: number
      status: string
      deleted_at?: string | null
    }[]
    return annoSig(rows) !== knownAnnoSig.current
  }, [id])

  const { stale, reset: resetStale } = useStaleWatch({
    enabled: !!task,
    resetKey: id,
    probe: taskStaleProbe,
  })

  // Reload from server truth, discarding local title/description drafts
  // (the user accepted that when clicking Reload on the banner):
  // ``reload`` -> ``apply`` rehydrates every field, and the annotations
  // are refetched alongside.
  async function reloadStale() {
    await reload()
    await reloadDescAnnotations()
    resetStale()
  }

  // Send only the changed axis: if the other axis was unset (NULL in
  // the DB) we must not silently push the local default. The backend
  // re-derives ``priority`` whenever both axes end up non-NULL after
  // the patch (and leaves it untouched otherwise).
  function onImp(n: number) {
    setImportance(n)
    void autosave({ importance: n })
  }
  function onUrg(n: number) {
    setUrgency(n)
    void autosave({ urgency: n })
  }
  // What we send to /tasks/{id} as ``due_date``: empty date clears the
  // deadline; with NO time we send a bare ``YYYY-MM-DD`` (date-only
  // intent) and the backend anchors it to end-of-day in the user's
  // configured timezone (the single source of truth, so SPA/MCP/API
  // agree); with a time we send the explicit instant as a UTC ISO.
  function buildDueIso(date: string, time: string): string | null {
    if (!date) return null
    if (!time) return date
    // datetime-local interprets "YYYY-MM-DDTHH:MM(:SS)?" as local;
    // toISOString then yields the matching UTC instant.
    return new Date(`${date}T${time}`).toISOString()
  }
  function onDueDate(v: string) {
    setDueDate(v)
    void autosave({ due_date: buildDueIso(v, dueTime) })
  }
  function onDueTime(v: string) {
    setDueTime(v)
    // Setting only a time without a date is meaningless; we autosave
    // only when the date is present (the date input is the anchor).
    if (dueDate) void autosave({ due_date: buildDueIso(dueDate, v) })
  }
  // Appointment promotion / edit (migration 0094). Save the pair
  // atomically: the backend CHECK constraint rejects half-set inputs,
  // so we ONLY autosave once both fields have a value. A partial
  // input (user just typed the start, hasn't filled duration yet) is
  // a no-op — earlier we cleared both here, which reset the input the
  // user had just typed (reproduced on task a3d1f5f4 item 2).
  //
  // Demoting back to a plain task is a deliberate action: the user
  // clicks "clear appointment" → ``clearAppointment()`` below sends
  // the explicit ``{start_at: null, duration_minutes: null}`` pair.
  async function saveAppointment(startLocal: string, minutes: number | '') {
    if (!startLocal || !minutes) return
    const iso = new Date(startLocal).toISOString()
    await autosave({ start_at: iso, duration_minutes: Number(minutes) })
  }
  function onApptStart(v: string) {
    setApptStartAt(v)
    void saveAppointment(v, apptDuration)
  }
  function onApptDuration(v: string) {
    const n = v ? Number(v) : ''
    setApptDuration(n)
    void saveAppointment(apptStartAt, n)
  }
  function clearAppointment() {
    setApptStartAt('')
    setApptDuration('')
    void autosave({ start_at: null, duration_minutes: null })
  }
  function commitEstimate(v: string) {
    void autosave({ estimate_effort_h: v.trim() ? v.trim() : null })
  }
  function onBill(v: '' | 'yes' | 'no') {
    setBill(v)
    void autosave({ billable: v === '' ? null : v === 'yes' })
  }

  async function reloadReminders() {
    const { data } = await api.GET('/tasks/{task_id}/reminders', {
      params: { header: workspaceHeader(), path: { task_id: id } },
    })
    if (data) setReminders(data)
  }

  async function addReminder() {
    setErr(null)
    // authFetch, not the typed client: ReminderIn.channels is not in the
    // committed OpenAPI schema yet, and regenerating it would pull in
    // unrelated in-flight changes.
    const res = await authFetch(`/tasks/${id}/reminders`, {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({
        offset_minutes: Number(remOff),
        channels: remChannels.length ? remChannels : null,
      }),
    })
    if (!res.ok) {
      setErr(t('error.generic'))
      return
    }
    setRemChannels([])
    await reloadReminders()
  }

  async function removeReminder(rid: string) {
    setErr(null)
    const { error } = await api.DELETE(
      '/tasks/{task_id}/reminders/{reminder_id}',
      {
        params: {
          header: workspaceHeader(),
          path: { task_id: id, reminder_id: rid },
        },
      },
    )
    if (error) {
      setErr(errMessage(error))
      return
    }
    await reloadReminders()
  }

  // Create a fresh work note already linked to this task and jump
  // into it (time logged there is billed to this task).
  async function newWorkNote() {
    const { data, error } = await api.POST('/tasks/{task_id}/notes', {
      params: { header: workspaceHeader(), path: { task_id: id } },
      body: { title: title || t('notes.untitled') },
    })
    if (error || !data) {
      setErr(errMessage(error))
      return
    }
    rememberSimilar(data.id, data.similar_existing)
    leave(`/notes/${data.id}`)
  }

  function fmtOffset(m: number): string {
    if (m === 0) return t('tasks.remAtDue')
    if (m % 10080 === 0) return t('tasks.remBefore', { v: `${m / 10080}w` })
    if (m % 1440 === 0) return t('tasks.remBefore', { v: `${m / 1440}d` })
    if (m % 60 === 0) return t('tasks.remBefore', { v: `${m / 60}h` })
    return t('tasks.remBefore', { v: `${m}m` })
  }

  // Free-form facets only: the structural pair moves through PATCH
  // (see the TagPicker below), and detaching either of the two is
  // refused by the API anyway (TAG_STRUCTURAL_REQUIRED).
  async function addTag(tagId: string) {
    setTagErr(null)
    const { error } = await api.POST('/tasks/{task_id}/tags', {
      params: { header: workspaceHeader(), path: { task_id: id } },
      body: { tag_id: tagId },
    })
    if (error) {
      setTagErr(errMessage(error))
      return
    }
    await reload()
  }

  async function removeTag(tagId: string) {
    setTagErr(null)
    const { error } = await api.DELETE('/tasks/{task_id}/tags/{tag_id}', {
      params: {
        header: workspaceHeader(),
        path: { task_id: id, tag_id: tagId },
      },
    })
    if (error) {
      setTagErr(errMessage(error))
      return
    }
    await reload()
  }

  // Open (creating on first use) this task's work note. Writing in it
  // is billable: the note is linked to the task, so its timer feeds
  // the task → project → client.
  async function openWorkNote() {
    setErr(null)
    const { data, error } = await api.POST('/tasks/{task_id}/note', {
      params: { header: workspaceHeader(), path: { task_id: id } },
    })
    if (error || !data) {
      setErr(errMessage(error))
      return
    }
    leave(`/notes/${data.id}`)
  }

  const titleOf = (tid: string) =>
    allTasks.find((x) => x.id === tid)?.title ?? tid.slice(0, 8)

  // Autosave covers every field. A "save now" button is intentionally
  // gone — the debounced effect above flushes title/description ~1s
  // after the user stops typing, and onSave is kept only as the form's
  // onSubmit fallback (Enter in the title input still saves
  // immediately instead of waiting for the debounce).
  //
  // Computed ABOVE the early returns because useUnsavedGuard is a hook:
  // a debounce window still pending is exactly the moment an automatic
  // reload onto a new build would eat the user's typing.
  const dirty =
    !!task && (title !== task.title || description !== (task.description ?? ''))
  useUnsavedGuard(dirty)

  if (err && !task) return <p className="err">{err}</p>
  if (!task) return <p>{t('tasks.loading')}</p>

  return (
    <section className="card card--wide taskdetail">
      {stale && (
        <RefreshHint
          dirty={dirty}
          onReload={() => void reloadStale()}
          onDismiss={resetStale}
        />
      )}
      <SimilarExisting kind="task" id={id} />
      {(() => {
        const headerActions = (
          <div
            className={
              'taskdetail__headeractions' + (headSlot ? ' taskdetail__headeractions--nav' : '')
            }
          >
            <div className="taskdetail__work">
              {task && (
                <div className="taskdetail__navfield">
                  <span className="taskdetail__fieldlabel">{t('tasks.state')}</span>
                  <TaskStateControl task={task} graph={graph} moves={moves} />
                </div>
              )}
              <div className="taskdetail__prioritybar">
                <label className="taskdetail__navfield taskdetail__priorityctrl">
                  <span className="taskdetail__fieldlabel">{t('tasks.importance')}</span>
                  <ScaleSelect
                    value={importance}
                    onChange={onImp}
                    labelsKey="tasks.impLabels"
                  />
                </label>
                <label className="taskdetail__navfield taskdetail__priorityctrl">
                  <span className="taskdetail__fieldlabel">{t('tasks.urgency')}</span>
                  <ScaleSelect
                    value={urgency}
                    onChange={onUrg}
                    labelsKey="tasks.urgLabels"
                  />
                </label>
                <PriorityChip
                  priority={task.priority}
                  score={task.importance * task.urgency}
                />
              </div>
              <TaskTimer taskId={id} />
              <span className="taskdetail__savestate hint" aria-live="polite">
                {dirty ? t('tasks.unsaved') : t('tasks.saved')}
              </span>
            </div>
            <div className="taskdetail__tools">
              {!inDialog && (
                <CopyIdButton
                  id={id}
                  label={t('tasks.copyId')}
                  copiedLabel={t('tasks.idCopied')}
                />
              )}
              <PinButton kind="task" id={id} />
              <FocusHereButton tags={task?.tags} variant="icon" />
              <button
                type="button"
                className="btn--sm"
                onClick={() => void onNewChild()}
                title={t('tasks.newChildHint')}
              >
                {t('tasks.newChild')}
              </button>
              <button
                type="button"
                className="btn--ghost btn--sm taskdetail__panelbtn"
                aria-expanded={propsOpen}
                onClick={() => setPropsOpen((v) => !v)}
                title={propsOpen ? t('tasks.hideProperties') : t('tasks.showProperties')}
              >
                {propsOpen ? t('tasks.hideProperties') : t('tasks.showProperties')}
              </button>
              <MoreMenu
                items={[
                  { label: t('tasks.archive'), onSelect: () => void onArchive() },
                  { label: t('tasks.delete'), onSelect: () => void onDelete(), danger: true },
                ]}
              />
            </div>
          </div>
        )
        return (
          <>
            {headSlot && createPortal(headerActions, headSlot)}
            <header className="taskdetail__header">
              <DecidedNotice decision={task.decided_against} />
              <WaitNotice title={task.title} holds={task.held_back_by ?? []} ask={endWait} />
              {endedWaits}
              <TaskHold key={id} taskId={id} possession={possession} onChanged={reload} />
              {!headSlot && headerActions}
            </header>
          </>
        )
      })()}
      {task.deleted_at != null && (
        <p className="banner">
          {t('trash.deleted')}
          <button type="button" className="btn--sm" onClick={() => void onRestore()}>
            {t('trash.undelete')}
          </button>
        </p>
      )}
      {task.deleted_at == null && task.is_archived && (
        <p className="banner">
          {t('trash.archived')}
          <button type="button" className="btn--sm" onClick={() => void onUnarchive()}>
            {t('trash.unarchive')}
          </button>
        </p>
      )}
      {task.assignee_kind ? (
        <p className="taskdetail__badges">
          <IdentityBadge
            kind={task.assignee_kind}
            handle={task.assignee_handle ?? null}
          />
        </p>
      ) : task.created_by_kind === 'ai_assistant' ||
        task.created_by_kind === 'mcp_token' ? (
        <p className="taskdetail__badges">
          <IdentityBadge
            kind={task.created_by_kind}
            handle={task.created_by_handle ?? null}
            label={task.created_by_label ?? null}
            title={t('tasks.aiCreatedTitle', {
              handle:
                task.created_by_label ?? task.created_by_handle ?? '',
            })}
          />
        </p>
      ) : task.executor_kind === 'llm_agent' ? (
        <p className="taskdetail__badges">
          <span className="aibadge" title={t('tasks.aiTitle')}>
            {t('tasks.aiBadge')}
          </span>
        </p>
      ) : null}
      {/* Title spans full width above the two-pane grid (issue-tracker
          layout). Its own <form> keeps Enter-to-flush; onBlur flushes
          too, so the title is never lost on a quick exit. */}
      <form className="taskdetail__titleform" onSubmit={(e) => void onSave(e)}>
        <label className="taskdetail__titlelabel">
          {t('tasks.newTitle')}
          <input
            required
            className="taskdetail__title"
            value={title}
            onChange={(e) => setTitle(e.target.value)}
            onBlur={() => flushText()}
          />
        </label>
      </form>
      <div
        className={
          'taskdetail__grid' +
          (propsOpen ? '' : ' taskdetail__grid--asideclosed')
        }
      >
        <main className="taskdetail__main">
        <div className="field taskdetail__body">
          {/* Two tabs side by side: markdown body and structured checklist.
              Both fields live on every task; the user picks what to use.
              Voice / agent automations target the checklist via the
              dedicated /tasks/{id}/checklist endpoints. */}
          <div
            className="tabs"
            role="tablist"
            aria-label={t('tasks.description')}
          >
            <button
              type="button"
              role="tab"
              aria-selected={activeTab === 'description'}
              className={`tabs__tab${activeTab === 'description' ? ' is-active' : ''}`}
              onClick={() => setActiveTab('description')}
            >
              {t('tasks.descriptionTab')}
            </button>
            <button
              type="button"
              role="tab"
              aria-selected={activeTab === 'checklist'}
              className={`tabs__tab${activeTab === 'checklist' ? ' is-active' : ''}`}
              onClick={() => setActiveTab('checklist')}
            >
              {t('tasks.checklistTab')}{' '}
              <span className="muted">
                {t('tasks.checklistCount', {
                  done: checklistCount.done,
                  total: checklistCount.total,
                })}
              </span>
            </button>
          </div>
          <div role="tabpanel" hidden={activeTab !== 'description'}>
            <RichEditor
              value={description}
              onChange={setDescription}
              imageUploadParent={{ kind: 'task', id: task.id }}
              filename={task.title}
              annotations={descAnchors}
              inlineAnnotations={{
                docKind: 'task_description',
                docId: id,
                rows: descAnnotations,
                reload: reloadDescAnnotations,
                onDocMutated: reload,
              }}
              viewRef={descViewRef}
            />
            <AnnotationsPanel
              docKind="task_description"
              docId={id}
              rows={descAnnotations}
              reload={reloadDescAnnotations}
              loadError={descAnnoError}
              onDocMutated={reload}
              imageUploadParent={{ kind: 'task', id: task.id }}
              title={t('annotations.diaryTitle', {
                defaultValue: 'Work diary, comments & suggestions',
              })}
              onJumpToAnchor={(a) => descViewRef.current?.scrollToAnnotation(a) ?? false}
            />
          </div>
          <div role="tabpanel" hidden={activeTab !== 'checklist'}>
            <ChecklistPanel
              owner={{ kind: 'task', id: task.id }}
              initial={task.checklist ?? []}
              onCountChange={(done, total) =>
                setChecklistCount({ done, total })
              }
              disabled={task.deleted_at != null || task.is_archived}
            />
          </div>
        </div>
        {err && <p className="err">{err}</p>}
        </main>
        <aside
          className={
            'taskdetail__aside' +
            (!propsOpen ? ' taskdetail__aside--collapsed' : '')
          }
          hidden={!isMobile && !propsOpen}
        >
          {isMobile ? (
            <button
              type="button"
              className="taskdetail__propstoggle"
              aria-expanded={propsOpen}
              onClick={() => setPropsOpen((v) => !v)}
            >
              {t('tasks.properties')}
              <span aria-hidden="true">{propsOpen ? ' ▾' : ' ▸'}</span>
            </button>
          ) : (
            <h2 className="taskdetail__asideh">{t('tasks.properties')}</h2>
          )}
          {propsOpen && (
            <div className="taskdetail__asidebody">
              {!headSlot && (
                <div className="row">
                  <label>
                    {t('tasks.importance')}
                    <ScaleSelect
                      value={importance}
                      onChange={onImp}
                      labelsKey="tasks.impLabels"
                    />
                  </label>
                  <label>
                    {t('tasks.urgency')}
                    <ScaleSelect
                      value={urgency}
                      onChange={onUrg}
                      labelsKey="tasks.urgLabels"
                    />
                  </label>
                  <PriorityChip
                    priority={task.priority}
                    score={task.importance * task.urgency}
                  />
                </div>
              )}
              <fieldset className="taskdetail__assignee">
                <legend>{t('assigneePicker.label')}</legend>
                <AssigneePicker
                  value={task.assignee_handle ?? null}
                  onChange={(next) => void autosave({ assignee_handle: next ?? '' })}
                />
              </fieldset>
              <div className="taskdetail__structural">
                <TagPicker
                  selected={task?.tags ?? []}
                  all={tags}
                  error={tagErr}
                  structural={{
                    mode: 'task',
                    projects,
                    // The named pair on TaskPatchIn, not attach/detach on
                    // /tasks/{id}/tags: "this task is now on that
                    // project" is ONE intent, it rides the same
                    // expected_version envelope as every other field, and
                    // the response is the canonical TaskOut. A task never
                    // drops its pair (TAG_STRUCTURAL_REQUIRED), so null
                    // cannot reach here from mode="task".
                    onSetClient: (cid) => {
                      if (cid) void autosave({ client_tag_id: cid }, setTagErr)
                    },
                    onSetProject: (pid) => {
                      if (pid) void autosave({ project_tag_id: pid }, setTagErr)
                    },
                  }}
                  onAdd={(tid) => void addTag(tid)}
                  onRemove={(tid) => void removeTag(tid)}
                />
              </div>
              <div className="row">
                <label>
                  {t('tasks.due')}
                  <input
                    type="date"
                    value={dueDate}
                    onChange={(e) => onDueDate(e.target.value)}
                  />
                </label>
                <label>
                  {t('tasks.dueTime')}
                  <input
                    type="time"
                    value={dueTime}
                    onChange={(e) => onDueTime(e.target.value)}
                    disabled={!dueDate}
                  />
                </label>
              </div>
              <PropsGroup
                title={t('tasks.propsScheduleBilling')}
                initiallyOpen={Boolean(
                  estimate.trim() || bill || apptStartAt || apptDuration || reminders.length > 0,
                )}
              >
                  {(() => {
                    const isPreset =
                      estimate.trim() !== '' &&
                      !estCustom &&
                      presets.some((p) => Number(p) === Number(estimate))
                    const selVal = isPreset ? String(Number(estimate)) : 'custom'
                    return (
                      <label>
                        {t('tasks.estimate')}
                        <span className="row">
                          <select
                            className="est__sel"
                            value={selVal}
                            onChange={(e) => {
                              const v = e.target.value
                              if (v === 'custom') {
                                setEstCustom(true)
                              } else {
                                setEstimate(v)
                                setEstCustom(false)
                                commitEstimate(v)
                              }
                            }}
                          >
                            {presets.map((p) => (
                              <option key={p} value={String(Number(p))}>
                                {formatHours(Number(p))}
                              </option>
                            ))}
                            <option value="custom">{t('tasks.estCustom')}</option>
                          </select>
                          {!isPreset && (
                            <input
                              type="number"
                              min={0}
                              step="0.25"
                              placeholder={t('tasks.estPlaceholder')}
                              value={estimate}
                              onChange={(e) => setEstimate(e.target.value)}
                              onBlur={(e) => commitEstimate(e.target.value)}
                            />
                          )}
                        </span>
                      </label>
                    )
                  })()}
                  <label>
                    {t('tasks.billable')}
                    <select
                      value={bill}
                      onChange={(e) => onBill(e.target.value as '' | 'yes' | 'no')}
                    >
                      <option value="">{t('tasks.billInherit')}</option>
                      <option value="yes">{t('tasks.billYes')}</option>
                      <option value="no">{t('tasks.billNo')}</option>
                    </select>
                  </label>
                  <fieldset className="taskdetail__appointment">
                    <legend>{t('tasks.appointment')}</legend>
                    <p className="hint">{t('tasks.appointmentHint')}</p>
                    <div className="row">
                      <label>
                        {t('tasks.appointmentStart')}
                        <input
                          type="datetime-local"
                          value={apptStartAt}
                          onChange={(e) => onApptStart(e.target.value)}
                        />
                      </label>
                      <label>
                        {t('tasks.appointmentDuration')}
                        <input
                          type="number"
                          min={1}
                          step={5}
                          value={apptDuration}
                          onChange={(e) => onApptDuration(e.target.value)}
                          placeholder="min"
                        />
                      </label>
                      {(apptStartAt || apptDuration) && (
                        <button
                          type="button"
                          className="ghost"
                          onClick={() => clearAppointment()}
                          title={t('tasks.appointmentClear')}
                        >
                          {t('tasks.appointmentClear')}
                        </button>
                      )}
                    </div>
                  </fieldset>
                  <div>
                    <strong>{t('tasks.reminders')}</strong>{' '}
                    <span className="hint">{t('tasks.remHint')}</span>
                    <div className="row" style={{ flexWrap: 'wrap' }}>
                      {reminders.map((r) => {
                        const ch = (r as { channels?: string[] | null }).channels
                        return (
                          <span key={r.id} className="chip">
                            {fmtOffset(r.offset_minutes)}
                            {ch && ch.length ? ` · ${ch.join('/')}` : ''}
                            <button
                              type="button"
                              className="btn--ghost btn--sm"
                              onClick={() => void removeReminder(r.id)}
                            >
                              ✕
                            </button>
                          </span>
                        )
                      })}
                    </div>
                    <div className="row">
                      <select
                        value={remCustom ? 'custom' : remOff}
                        onChange={(e) => {
                          const v = e.target.value
                          if (v === 'custom') {
                            setRemCustom(true)
                          } else {
                            setRemCustom(false)
                            setRemOff(v)
                          }
                        }}
                      >
                        <option value="0">{t('tasks.remAtDue')}</option>
                        <option value="5">{t('tasks.remBefore', { v: '5m' })}</option>
                        <option value="10">{t('tasks.remBefore', { v: '10m' })}</option>
                        <option value="30">{t('tasks.remBefore', { v: '30m' })}</option>
                        <option value="60">{t('tasks.remBefore', { v: '1h' })}</option>
                        <option value="240">{t('tasks.remBefore', { v: '4h' })}</option>
                        <option value="1440">{t('tasks.remBefore', { v: '1d' })}</option>
                        <option value="2880">{t('tasks.remBefore', { v: '2d' })}</option>
                        <option value="10080">{t('tasks.remBefore', { v: '1w' })}</option>
                        <option value="custom">{t('tasks.remCustom')}</option>
                      </select>
                      {remCustom && (
                        <input
                          type="text"
                          inputMode="numeric"
                          pattern="[0-9]*"
                          placeholder={t('tasks.remCustomPh')}
                          value={remOff}
                          onChange={(e) => {
                            const digits = e.target.value.replace(/\D+/g, '')
                            setRemOff(digits)
                          }}
                        />
                      )}
                      <span className="hint">{t('tasks.remChannels')}</span>
                      {['email', 'telegram', 'webpush'].map((c) => (
                        <label key={c} className="chip">
                          <input
                            type="checkbox"
                            checked={remChannels.includes(c)}
                            onChange={(e) =>
                              setRemChannels((xs) =>
                                e.target.checked ? [...xs, c] : xs.filter((x) => x !== c),
                              )
                            }
                          />{' '}
                          {c}
                        </label>
                      ))}
                      <button
                        type="button"
                        className="btn--sm"
                        onClick={() => void addReminder()}
                      >
                        {t('tasks.remAdd')}
                      </button>
                    </div>
                  </div>
              </PropsGroup>
              <PropsGroup
                title={t('tasks.propsGovernance')}
                initiallyOpen={Boolean(task.verifier_handle || task.owner_id)}
              >
                  <fieldset className="taskdetail__verifier">
                    <legend>{t('verifierPicker.label')}</legend>
                    <p className="hint">{t('verifierPicker.hint')}</p>
                    <AssigneePicker
                      value={task.verifier_handle ?? null}
                      onChange={(next) => void saveVerifier(next)}
                      labels={{
                        none: t('verifierPicker.none'),
                        clear: t('verifierPicker.clear'),
                      }}
                    />
                  </fieldset>
                  <fieldset className="taskdetail__owner">
                    <legend>{t('tasks.ownerLabel')}</legend>
                    <p className="hint">{t('tasks.ownerHint')}</p>
                    <OwnerPicker
                      value={task.owner_id ?? null}
                      onChange={(nextOwnerId) =>
                        void autosave({ owner_id: nextOwnerId })
                      }
                    />
                  </fieldset>
              </PropsGroup>
            </div>
          )}
        </aside>
      </div>

      <section className="taskdetail__connections">
        {/* Every connection of the task, from every mechanism, in one panel
            (ADR-0077): subtasks, dependencies, related tasks, notes, and
            mentions written in a body. */}
        <ConnectionsPanel
          kind="task"
          id={id}
          readAgain={waitsRead}
          onChanged={() => void reload()}
          endWait={endWait}
          putBack={putBack}
        />
        <WrittenBacklinksPanel targetKind="task" targetId={id} onlyAmbiguous />
        <div className="row">
          <button type="button" className="btn--sm" onClick={() => void openWorkNote()}>
            {t('tasks.workNote')}
          </button>
          <button type="button" className="btn--sm" onClick={() => void newWorkNote()}>
            {t('tasks.newWorkNote')}
          </button>
        </div>
      </section>

      <TaskEscalation taskId={id} version={task.version} onChanged={() => void reload()} />
      <TaskDecisions taskId={id} stateId={task.state_id} onChanged={() => void reload()} />

      <TaskChecks taskId={id} version={task.version} />

      <h2>{t('coord.title')}</h2>
      <CoordinationPanel
        taskId={id}
        offered={task.offered ?? false}
        titleOf={titleOf}
        onChanged={() => void reload()}
      />

      <GardenSuggestionsPanel nodeId={id} nodeKind="task" onApplied={() => void reload()} />

      {task.duration_minutes != null && task.start_at != null && (
        <ParticipantsSection
          taskId={id}
          assigneeIdentityId={task.assignee_id ?? null}
        />
      )}

      <h2>{t('attach.title')}</h2>
      <Attachments taskId={id} />

      {task.executor_kind === 'llm_agent' && (
        <>
          <h2>{t('agentrun.title')}</h2>
          <AgentRunPanel taskId={id} />
        </>
      )}

      <RevisionsPanel
        kind="task"
        id={id}
        version={task.version}
        current={task as unknown as Record<string, unknown>}
        onRestored={() => void reload()}
      />
    </section>
  )
}
