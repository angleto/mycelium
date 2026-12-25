import { useCallback, useEffect, useMemo, useState, type FormEvent } from 'react'
import { Link } from 'react-router-dom'
import { useTranslation } from 'react-i18next'
import i18n from '../i18n'
import { api, errMessage, errParam, searchTasksByText, workspaceHeader } from '../api/client'
import { openEntity, seedEntity } from '../lib/open'
import { rememberSimilar } from '../lib/similar'
import { SimilarExisting } from '../components/SimilarExisting'
import { useChangeWatch, watermarkProbe } from '../lib/useChangeWatch'
import { useSession } from '../auth/useSession'
import { TagChip } from '../components/TagChip'
import { PriorityChip } from '../components/PriorityChip'
import { IdentityBadge } from '../components/IdentityBadge'
import { TaskKanban } from '../components/TaskKanban'
import { SearchSnippet } from '../components/SearchSnippet'
import { commentSnippetsByTask } from '../lib/searchSnippet'
import { LeaseBadge } from '../components/LeaseBadge'
import { WaitBadge } from '../components/Waits'
import { SessionsSummary } from '../components/SessionsSummary'
import { RecentTasks } from '../components/RecentTasks'
import { PinnedTasks } from '../components/PinnedTasks'
import { TaskQuickActions } from '../components/TaskQuickActions'
import { WaitingForPerson } from '../components/TaskEscalation'
import { decideAndClose, decideWontfix } from '../lib/decisions'
import {
  bulkMoves,
  evidenceOf,
  sendMove,
  useTaskMoves,
  useTransitionGraph,
} from '../lib/taskMoves'
import { TaskStateControl } from '../components/TaskStateControl'
import { TagPickerGrid } from '../components/TagPickerGrid'
import { leadByCode } from '../lib/codeFirst'
import { useAddressParams } from '../lib/currentAddress'
import { useFocus } from '../lib/focus'
import { usePersistedFlag } from '../lib/persistedFlag'
import { useSearchBoxText } from '../lib/useSearchBoxText'
import { useLinkedClientProject } from '../lib/linkedClientProject'
import {
  getFreeTextTokens,
  parseFilter,
} from '../lib/taskFilter'
import { usePossessions } from '../lib/usePossessions'
import type { Lease } from '../shared'
import type { components } from '../shared'
import { Toggle } from '../components/Toggle'
import { fmtDateTime } from '../lib/tz'
import { formatDate } from '../lib/formatDate'


type View = 'kanban' | 'list'
// One page of possessions. Bounded by the sessions running at once,
// which is a small number by construction: a lease exists only while
// work is in flight and expires by itself.
const LEASE_PAGE = 500
const VIEW_KEY = 'mycelium.tasks.view'
const SCOPE_KEY = 'mycelium.tasks.scope'
const DATEFOCUS_KEY = 'mycelium.tasks.dateFocus'

type Scope = 'all' | 'today' | 'week' | 'month'
const SCOPES: ReadonlyArray<Scope> = ['all', 'today', 'week', 'month'] as const

function defaultScope(): Scope {
  try {
    const v = localStorage.getItem(SCOPE_KEY)
    if (v === 'all' || v === 'today' || v === 'week' || v === 'month') return v
  } catch {
    /* private mode / quota: fall through */
  }
  return 'all'
}

function defaultDateFocus(): boolean {
  try {
    return localStorage.getItem(DATEFOCUS_KEY) === '1'
  } catch {
    return false
  }
}

// Pick the "date" of a task for scope/date-focus filtering. Appointment
// tasks (start_at + duration_minutes) use start_at; reminders / deadline
// tasks use due_date; plain tasks have no date and never match.
function taskDate(tk: {
  start_at?: string | null
  due_date?: string | null
}): Date | null {
  if (tk.start_at) return new Date(tk.start_at)
  if (tk.due_date) {
    // due_date is a YYYY-MM-DD string; anchor at local midnight so the
    // window math below stays in the user's timezone.
    const [y, m, d] = tk.due_date.split('-').map(Number)
    return new Date(y, (m ?? 1) - 1, d ?? 1)
  }
  return null
}

// Inclusive-start, exclusive-end window for the given scope. Week is
// Monday-anchored (Europe convention); month is calendar month.
function scopeWindow(scope: Scope, now: Date): [Date, Date] | null {
  if (scope === 'all') return null
  const start = new Date(now)
  start.setHours(0, 0, 0, 0)
  const end = new Date(start)
  if (scope === 'today') {
    end.setDate(end.getDate() + 1)
  } else if (scope === 'week') {
    const dow = start.getDay() || 7 // Sun=0 -> 7
    start.setDate(start.getDate() - (dow - 1))
    end.setTime(start.getTime())
    end.setDate(end.getDate() + 7)
  } else {
    start.setDate(1)
    end.setTime(start.getTime())
    end.setMonth(end.getMonth() + 1)
  }
  return [start, end]
}

// Default view per viewport. Mobile (≤768px) ALWAYS starts on the
// dense list: a single kanban column on a phone is just a vertical
// scroll with extra chrome — the list does the same in less space. The
// user can still toggle to kanban for the current visit via the
// view-tabs, but the choice is not persisted on mobile (see save
// effect below) so a future visit comes back to list. Desktop respects
// the saved preference and falls back to kanban.
function isMobileViewport(): boolean {
  return (
    typeof window !== 'undefined' &&
    !!window.matchMedia &&
    window.matchMedia('(max-width: 768px)').matches
  )
}
function defaultView(): View {
  if (isMobileViewport()) return 'list'
  try {
    const saved = localStorage.getItem(VIEW_KEY)
    if (saved === 'kanban' || saved === 'list') return saved
  } catch {
    /* private mode / quota: fall through to viewport default */
  }
  return 'kanban'
}

type Task = components['schemas']['TaskOut']
type Tag = components['schemas']['TagOut']
type Project = components['schemas']['ProjectOut']
type State = components['schemas']['StateOut']
type Wf = components['schemas']['WorkflowOut']
type Client = components['schemas']['ClientOut']

// How many tag chips a LIST row renders before the rest collapse into a
// "+N". Three, because the tag cell is capped at 40% of the row and three
// chips of ordinary length (measured: ~250px for
// "fatturazione / sdi / compliance") is what fits on one line at the
// content width a 1440px window leaves after the 232px rail. The board
// card is not capped: it owns its own width and wraps without cost.
const LIST_TAGS_SHOWN = 3

// The default transport for the watch below. Module scope because it
// closes over nothing this component owns: the workspace travels on the
// header the shared client attaches, not in this closure.
const taskWatermark = watermarkProbe('tasks')

// Tasks surface: quick-add (title + due + client/project) with inline
// create; the rows are title-left / actions-right with a colored
// priority chip and a clock-play/clock-stop timer. Importance/urgency
// are set on the detail view --- the quick-add lets the backend apply
// its Low/Low default so the SPA never duplicates a default value.
export function TasksRoute() {
  const { t } = useTranslation()
  const [searchParams, writeParams] = useAddressParams()
  const session = useSession()
  const activeId = session?.workspaceId
  const {
    inFocus,
    active: focusActive,
    clientId: focusClientId,
    projectId: focusProjectId,
  } = useFocus()
  const [tasks, setTasks] = useState<Task[]>([])
  // Possession (ADR-0063), workspace-wide and in ONE request rather than
  // one per row. Without it a taken card looks free until somebody opens
  // it, which with ten sessions pulling from the same column is the
  // collision this mechanism exists to prevent, discovered too late.
  const [leases, setLeases] = useState<Lease[]>([])
  // Who passed each task on. Read beside the live holds and never shown
  // on top of one: a card somebody is holding cannot be picked up, so
  // its provenance decides nothing, while a free card's provenance
  // decides everything -- the check is done by somebody other than
  // whoever did the work.
  const [handedOff, setHandedOff] = useState<Lease[]>([])
  // Live possessions are bounded by the sessions actually running, so
  // one page covers it; this says so out loud instead of quietly
  // dropping the oldest holds, which are the ones worth seeing.
  const [leasesCapped, setLeasesCapped] = useState(false)
  const [loading, setLoading] = useState(true)
  const [tags, setTags] = useState<Tag[]>([])
  // Projects come from /projects (not /tags) because only ProjectOut
  // carries client_tag_id, which we need to (a) filter the Project
  // dropdown by selected client and (b) auto-set Client when the user
  // picks a Project.
  const [projectsByClient, setProjectsByClient] = useState<Project[]>([])
  // Client picker is sourced from /clients (not /tags): that endpoint
  // side-effects ensure_default_client, so its response always carries
  // the Personal default. Pre-selecting from it can't lose a race with
  // the parallel /tags load (a brand-new user otherwise saw an empty
  // required client select until they reloaded).
  const [clientsList, setClientsList] = useState<Client[]>([])
  // ``filter`` (tag filter) and ``q`` (the structured + free-text query)
  // are the URL's source of truth, so they survive navigation away and
  // back, are bookmarkable, and reload cleanly. Earlier they were plain
  // component state and were silently dropped when the user opened a
  // task and returned (e.g. losing ``state:verify`` mid-triage). Writes
  // use ``replace`` so typing in the search box does not push a history
  // entry per keystroke; the prior list URL stays the Back target.
  const filter = searchParams.get('filter') ?? ''
  // The tag grid is a disclosure, remembered per profile (see the block that
  // renders it for why it starts closed).
  const [tagsOpen, setTagsOpen] = usePersistedFlag('mycelium.tasks.filtertags.open', false)
  // The tag the filter names, so the header can show it while the grid is
  // shut. `undefined` when the URL carries an id the tag list does not hold
  // (a deleted tag, a link from another workspace): the filter still applies,
  // and showing nothing is better than inventing a name for it.
  const activeTag = filter ? tags.find((g) => g.id === filter) : undefined
  const [q, setQ] = useSearchBoxText('q')
  const setFilter = useCallback(
    (next: string | ((cur: string) => string)) => {
      writeParams(
        (params) => {
          const cur = params.get('filter') ?? ''
          const val = typeof next === 'function' ? next(cur) : next
          if (val) params.set('filter', val)
          else params.delete('filter')
        },
        { replace: true },
      )
    },
    [writeParams],
  )
  const [title, setTitle] = useState('')
  // Eisenhower axes are NOT exposed in quick-add: the backend supplies
  // the Low/Low default (migration 0102), and the policy is that any
  // default lives in the service, not in the SPA. The user picks the
  // axes from the task detail view when needed.
  const [due, setDue] = useState('')
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState<string | null>(null)
  // The default workflow's states draw the board's columns and the
  // filters. Where a task may go is read from the task's own workflow
  // (``graph`` below), so a task of a project with its own workflow is
  // moved by its arcs, not by the default's.
  const [wfStates, setWfStates] = useState<State[]>([])
  const [sel, setSel] = useState<Set<string>>(new Set())
  const [bulkState, setBulkState] = useState('')
  const [bulkTag, setBulkTag] = useState('')
  const [bulkAssigneeHandle, setBulkAssigneeHandle] = useState('')
  const [bulkImportance, setBulkImportance] = useState('')
  const [bulkUrgency, setBulkUrgency] = useState('')
  const [bulkDueDate, setBulkDueDate] = useState('')
  const [bulkMsg, setBulkMsg] = useState<string | null>(null)
  const [bulkReason, setBulkReason] = useState('')
  // A bulk close into a state that asks for a person's decision records one
  // decision for the selection and cites it on each move.
  const [bulkCloseReason, setBulkCloseReason] = useState('')
  // Each task the bulk move could not move, with the server's reason,
  // written beside the bulk controls.
  const [bulkRefusals, setBulkRefusals] = useState<string[]>([])
  // Kanban hides columns whose state has ``is_hidden=true`` by default
  // (per-state UI hint set in /workflows).
  const [showHidden, setShowHidden] = useState(false)
  // List view hides terminal-state tasks (done/cancelled/...) by default
  // so the working list stays focused on open work; a toggle reveals
  // them. Kanban is unaffected (it has its own per-column hiding).
  const [hideTerminal, setHideTerminal] = useState(true)
  const [view, setView] = useState<View>(defaultView)
  useEffect(() => {
    // Mobile toggling is ephemeral by design (see defaultView): saving
    // a mobile kanban excursion to localStorage would override the
    // user's desktop default the next time they open the app on a
    // laptop, which is not what they asked for.
    if (isMobileViewport()) return
    try {
      localStorage.setItem(VIEW_KEY, view)
    } catch {
      /* ignore */
    }
  }, [view])
  // Scope (All/Today/Week/Month) narrows the visible set by date
  // window; date focus is the orthogonal toggle "only tasks with a
  // date". Both persisted per user via localStorage so the next visit
  // restores the same lens.
  const [scope, setScope] = useState<Scope>(defaultScope)
  const [dateFocus, setDateFocus] = useState<boolean>(defaultDateFocus)
  useEffect(() => {
    try {
      localStorage.setItem(SCOPE_KEY, scope)
    } catch {
      /* ignore */
    }
  }, [scope])
  useEffect(() => {
    try {
      localStorage.setItem(DATEFOCUS_KEY, dateFocus ? '1' : '0')
    } catch {
      /* ignore */
    }
  }, [dateFocus])
  // Server-side task search. The structured DSL stays client-side
  // (instant, no network); the free-text portion of the query goes to
  // /search?kinds=task, which uses the FTS + pgvector RRF pipeline so a
  // matched task whose title doesn't contain the query word (matched
  // via description, checklist text or semantic similarity) shows up.
  // The result decides the free text, ANDed with the structured atoms, so
  // ``state:in_progress checklist-only-word`` filters correctly: the
  // server returns tasks matching the word, the client narrows to
  // state=in_progress without a roundtrip. The client's own substring
  // match on the free text is kept alongside the server's hits rather
  // than ANDed with them: ANDed, a task the server found by a comment or
  // by meaning never showed, because its title does not hold the word
  // (task 5b1d64f0); kept, a tag name, which the server does not index,
  // still matches as it always did.
  //
  // ``serverIds === null`` means "no free-text in the query" -> no
  // intersection applied (back-compat: structured-only filters work
  // exactly as before). An empty Set means "free-text present, no
  // server hits" -> only the client's own substring matches remain.
  const [serverIds, setServerIds] = useState<Set<string> | null>(null)
  // The comment that found each task, for the rows a comment won: shown
  // under the task, in the list and on the board (docs/adr/0120).
  const [commentSnippets, setCommentSnippets] = useState<Map<string, string>>(new Map())
  const [searching, setSearching] = useState(false)
  useEffect(() => {
    const freeText = getFreeTextTokens(q.trim()).join(' ').trim()
    if (!freeText) {
      // External-state sync (drop stale search results when the user
      // clears the box). The eslint rule fires only on the CI runner
      // for now; disable explicitly so the build is green there.
      // eslint-disable-next-line react-hooks/set-state-in-effect
      setServerIds(null)
      setCommentSnippets(new Map())
      // eslint-disable-next-line react-hooks/set-state-in-effect
      setSearching(false)
      return
    }
    const ac = new AbortController()
    // eslint-disable-next-line react-hooks/set-state-in-effect
    setSearching(true)
    // 250ms debounce: fast enough to feel live, slow enough to not
    // flood the embedder on each keystroke.
    const handle = window.setTimeout(() => {
      void (async () => {
        try {
          const hits = await searchTasksByText(freeText, ac.signal)
          if (ac.signal.aborted) return
          setServerIds(
            new Set(
              hits
                .filter((h) => h.kind === 'task' && h.task_id)
                .map((h) => h.task_id as string),
            ),
          )
          setCommentSnippets(commentSnippetsByTask(hits))
        } catch {
          if (!ac.signal.aborted) {
            setServerIds(new Set())
            setCommentSnippets(new Map())
          }
        } finally {
          if (!ac.signal.aborted) setSearching(false)
        }
      })()
    }, 250)
    return () => {
      window.clearTimeout(handle)
      ac.abort()
    }
  }, [q])


  const {
    clientId,
    projectId,
    onPickClient,
    onPickProject,
    setClientId,
    setProjectId,
    filterProjectsByClient,
  } = useLinkedClientProject(projectsByClient)

  // Clients from /clients (which ensures the Personal default exists);
  // projects still come from /tags filtered by the selected client.
  //
  // ``clients`` is what the select offers: live clients, plus the current
  // selection when it has since been archived (see the fetch). ``clientsList``
  // is the raw response and must not be rendered directly.
  const clients = useMemo(() => {
    const live = clientsList.filter((c) => c.status !== 'archived')
    const cur = clientsList.find((c) => c.id === clientId)
    return cur && !live.some((c) => c.id === cur.id) ? [cur, ...live] : live
  }, [clientsList, clientId])
  const projects = filterProjectsByClient(tags.filter((x) => x.kind === 'project'))
  // The project decides a task's client, and a task with no project goes to
  // the default client's: naming another client alone is refused (task
  // 730f5d56). So under any other client the quick add asks for the project
  // before sending, and takes it by itself when there is only one.
  const client = clients.find((c) => c.id === clientId)
  const ofDefaultClient = !client || client.is_default
  const quickProjectId =
    projectId || (!ofDefaultClient && projects.length === 1 ? projects[0].id : '')
  // The only tags a bulk action may attach/detach: the structural pair
  // is per-task and moves the task (see bulkApplyTag).
  const freeFormTags = tags.filter(
    (x) => x.kind === 'generic' && x.status !== 'archived',
  )

  // A task always carries a client tag (and via the project, transitively
  // belongs to it). Pre-select the default client as soon as the list
  // arrives and nothing is selected yet; the first one when the default is
  // archived. The empty option in the picker is gone.
  useEffect(() => {
    if (clientId || clients.length === 0) return
    const def = clients.find((c) => c.is_default) ?? clients[0]
    if (def) setClientId(def.id)
  }, [clientId, clients])

  // Focus-mode sync (task 92a6973e): when the user picks a client
  // and/or project from the Focus sidebar, the Quick add row mirrors
  // that selection so a new task lands inside the focused scope
  // without an extra click. Runs only while focus is active; turning
  // focus off leaves the manual selection alone (no flapping).
  useEffect(() => {
    if (!focusActive) return
    if (focusClientId) setClientId(focusClientId)
    // Project narrowing is optional: when focus is client-only, the
    // quick-add project is cleared and asked for (``quickProjectId``); when
    // focus narrows to a specific project, mirror it.
    setProjectId(focusProjectId || '')
  }, [focusActive, focusClientId, focusProjectId, setClientId, setProjectId])

  // The possession of every task on this board. The sessions that hold it
  // are on their own page now (``SessionsSummary`` links to it). Refreshed on the same triggers as the task list: every
  // mutation this view makes that moves a state also ends a lease, and a
  // badge that outlives the hold it describes is worse than none.
  // Like ``loadTasks``, it says its own failure rather than rejecting: it
  // is started without being awaited.
  const loadPossession = useCallback(async () => {
    const h = workspaceHeader()
    let ls, ho
    try {
      ;[ls, ho] = await Promise.all([
        api.GET('/tasks/leases', { params: { header: h, query: { limit: LEASE_PAGE } } }),
        api.GET('/tasks/leases/last-handoff', {
          params: { header: h, query: { limit: LEASE_PAGE } },
        }),
      ])
    } catch {
      setErr(t('taskMove.listRereadFailed'))
      return
    }
    if (ls.data) {
      setLeases(ls.data)
      setLeasesCapped(ls.data.length >= LEASE_PAGE)
    }
    if (ho.data) setHandedOff(ho.data)
  }, [t])

  // Whether a hold still stands depends on the clock as much as on the
  // row, so the hook owns the clock and moves it at the next deadline
  // rather than on a poll.
  const possessions = usePossessions(leases, handedOff)

  // The reread after every write of this view, a move's included: it says
  // its own failure above the list rather than rejecting, so neither a
  // move's settle, nor the selection's loop, nor the change watch leaks a
  // rejection when the network drops.
  const loadTasks = useCallback(async () => {
    setErr(null)
    void loadPossession()
    let got
    try {
      got = await api.GET('/tasks', {
        params: {
          header: workspaceHeader(),
          // include_checklist=true so the free-text filter in
          // lib/taskFilter can match item text (e.g. "pane") on a
          // task whose title is just "Shopping list".
          query: {
            ...(filter ? { tag_id: filter } : {}),
            include_checklist: true,
          },
        },
      })
    } catch {
      setErr(t('taskMove.listRereadFailed'))
      return
    }
    const { data, error } = got
    if (error || !data) {
      setErr(errMessage(error))
      return
    }
    setTasks(data)
  }, [filter, loadPossession, t])

  // Where each task may go, in its own workflow, and the moves of the rows
  // and of the board: a refusal is shown at the task it is about.
  const graph = useTransitionGraph()
  const moves = useTaskMoves(graph, loadTasks)
  // The states every selected task can reach; a state that names each
  // task's original is moved one at a time.
  const {
    reachable: bulkReachable,
    targets: bulkTargets,
    byDuplicate: bulkByDuplicate,
  } = bulkMoves(
    tasks.filter((x) => sel.has(x.id)).map((x) => x.state_id),
    graph,
  )
  const bulkTarget = bulkTargets.find((s) => s.id === bulkState)

  // Agents write to this workspace while it is on screen, so the board and
  // the list re-read themselves rather than showing the snapshot they were
  // mounted with. ``loadTasks`` and not the mount effect: this refresh must
  // not raise the loading flag, or an agent moving a card every few seconds
  // would blank the view it is updating.
  useChangeWatch({
    enabled: !loading,
    resetKey: activeId ?? '',
    probe: taskWatermark,
    onChange: () => void loadTasks(),
  })

  useEffect(() => {
    let active = true
    void (async () => {
      setLoading(true)
      try {
        const h = workspaceHeader()
        const [tk, tg, pj, cl] = await Promise.all([
          api.GET('/tasks', {
            params: {
              header: h,
              query: {
                ...(filter ? { tag_id: filter } : {}),
                include_checklist: true,
              },
            },
          }),
          api.GET('/tags', { params: { header: h } }),
          // Archived included: this payload is NOT the project picker (that
          // one is /tags-fed, already archived-free) — it is the project ->
          // client MAP behind useLinkedClientProject. The focus record can
          // still name a since-archived project, and with its row missing
          // `profileFor` returns undefined, so the guard that drops a
          // project the newly picked client does not own stops firing and
          // the create is refused with TAG_CLIENT_PROJECT_MISMATCH.
          api.GET('/projects', {
            params: { header: h, query: { include_archived: true } },
          }),
          // /clients is the authoritative client list and side-effects
          // ``ensure_default_client``, so the Personal default always
          // EXISTS (it is still absent from the response if it has itself
          // been archived). It drives the client picker + pre-select
          // (clientsList) — see the note on that state.
          //
          // Archived included, then filtered locally for the select: the
          // focus record lives in localStorage and is not cleared when its
          // client is archived, so the quick-add row can be handed an id
          // the live list no longer contains. A `required` select whose
          // value matches no option renders blank and refuses to submit —
          // the archived client has to stay reachable as the CURRENT
          // value, exactly like TagPicker does for an attached tag.
          api.GET('/clients', {
            params: { header: h, query: { include_archived: true } },
          }),
        ])
        if (!active) return
        if (tk.data) setTasks(tk.data)
        else setErr(errMessage(tk.error))
        if (tg.data) setTags(tg.data)
        if (pj.data) setProjectsByClient(pj.data)
        if (cl.data) setClientsList(cl.data)
        void loadPossession()
      } catch {
        // The network dropped while the view was being read: said above
        // the list, never an unhandled rejection.
        if (active) setErr(i18n.t('taskMove.listRereadFailed'))
      } finally {
        if (active) setLoading(false)
      }
    })()
    return () => {
      active = false
    }
  }, [activeId, filter, loadPossession])

  useEffect(() => {
    let active = true
    void (async () => {
      try {
        const h = workspaceHeader()
        const wfs = await api.GET('/workflows', { params: { header: h } })
        if (!active || !wfs.data) return
        const def =
          wfs.data.find((w: Wf) => w.is_default) ?? wfs.data[0]
        if (!def) return
        const st = await api.GET('/workflows/{workflow_id}/states', {
          params: { header: h, path: { workflow_id: def.id } },
        })
        if (!active) return
        if (st.data) setWfStates(st.data)
      } catch {
        if (active) setErr(i18n.t('taskMove.listRereadFailed'))
      }
    })()
    return () => {
      active = false
    }
  }, [activeId])

  const [createdId, setCreatedId] = useState<string | null>(null)
  async function onCreate(e: FormEvent, openAfter = false) {
    e.preventDefault()
    setBusy(true)
    setErr(null)
    const { data, error } = await api.POST('/tasks', {
      params: { header: workspaceHeader() },
      body: {
        title,
        // Quick-add intentionally omits importance/urgency: the backend
        // defaults to Low/Low (4/4 -> derived priority 16) and that is
        // the single source of truth for the default. ``priority`` is
        // a calculated field and is never an input.
        executor_kind: 'human',
        necessity: 'should',
        // The structural pair is stated by name, not folded into
        // ``tag_ids``: the create door asserts each id's kind, so a
        // client picked in the project select is a 400 instead of a
        // task quietly filed under the wrong perimeter. Omitting the
        // project lets the backend fall back to the workspace default
        // (a task is never project-less, docs/adr/0050).
        ...(clientId ? { client_tag_id: clientId } : {}),
        ...(quickProjectId ? { project_tag_id: quickProjectId } : {}),
        ...(due ? { due_date: due } : {}),
      },
    })
    setBusy(false)
    if (error || !data) {
      setErr(errMessage(error))
      return
    }
    setTitle('')
    setDue('')
    rememberSimilar(data.id, data.similar_existing)
    // Said here when the person stays, and in the task when it opens.
    setCreatedId(openAfter ? null : data.id)
    if (openAfter) {
      // Skip the loadTasks() round-trip: we're leaving /tasks and the
      // detail route doesn't depend on the list cache. Navigation lands
      // straight on the editable surface (description, tags, assignee).
      // Hand the freshly-created TaskOut over (seedEntity) so the dialog
      // hydrates immediately and skips the GET /tasks/{id}: the
      // GET sometimes raced the create commit and surfaced "Task not
      // found" until the user refreshed. The other panels still load
      // their own data (states, tags, deps, reminders, notes,
      // relations) — only the task itself is hydrated from state.
      seedEntity(data.id, data)
      openEntity({ kind: 'task', id: data.id })
      return
    }
    await loadTasks()
  }

  function toggleSel(id: string) {
    setSel((s) => {
      const n = new Set(s)
      if (n.has(id)) n.delete(id)
      else n.add(id)
      return n
    })
  }

  // Bulk over the selection. Only a state every selected task can reach
  // is offered (``bulkTargets``), so nothing is skipped for the workflow;
  // what the server still refuses (a hold, an escalation, a stale version)
  // is listed task by task beside the controls.
  async function bulkApplyState() {
    const target = bulkTargets.find((s) => s.id === bulkState)
    if (!target) return
    const picked = tasks.filter((x) => sel.has(x.id))
    setErr(null)
    setBulkMsg(null)
    setBulkRefusals([])
    if (evidenceOf(target) === 'person_decision') {
      // One decision about the whole selection and the close of each task
      // citing it, as one act: the server records all of it or nothing, so
      // a refused close leaves neither the decision nor the other closes.
      // The refusal names the task it is about; the selection stays.
      if (bulkCloseReason.trim() === '') return
      const outcome = await sendMove(() =>
        decideAndClose(
          picked.map((x) => ({ task_id: x.id, expected_version: x.version, state_id: target.id })),
          bulkCloseReason,
        ),
      )
      if (!outcome.ok) {
        const about = picked.find((x) => x.id === errParam(outcome.error, 'task_id')) ?? picked[0]
        setBulkRefusals([
          t('taskMove.bulkRefused', { title: about.title, reason: outcome.refusal }),
        ])
        await loadTasks()
        return
      }
      setSel(new Set())
      setBulkState('')
      setBulkCloseReason('')
      try {
        await loadTasks()
      } finally {
        setBulkMsg(t('tasks.bulkResult', { applied: picked.length, skipped: 0 }))
      }
      return
    }
    let applied = 0
    const refused: string[] = []
    const kept = new Set<string>()
    // Each move ends in words whatever happens to its request, so a request
    // that never answers is one refused task and the loop goes on to the next.
    // The result line is written in ``finally``: whatever the reread does,
    // the person reads what the loop did.
    try {
      for (const tk of picked) {
        const outcome = await sendMove(async () => {
          const { error, response } = await api.POST('/tasks/{task_id}/state', {
            params: { header: workspaceHeader(), path: { task_id: tk.id } },
            body: { expected_version: tk.version, state_id: target.id },
          })
          return { error, status: response.status }
        })
        if (!outcome.ok) {
          kept.add(tk.id)
          refused.push(t('taskMove.bulkRefused', { title: tk.title, reason: outcome.refusal }))
        } else applied += 1
      }
      // What was refused stays selected, beside its reason.
      setSel(kept)
      setBulkState('')
      setBulkCloseReason('')
      setBulkRefusals(refused)
      await loadTasks()
    } finally {
      setBulkMsg(t('tasks.bulkResult', { applied, skipped: refused.length }))
    }
  }

  // One request of a selection loop, ended in words: null when the server
  // recorded it, otherwise why not. A request that throws (the network is
  // down, the connection drops) is one refused item and the loop goes on to
  // the next, as in bulkApplyState; nothing escapes the loop's handler.
  async function settleItem(request: () => Promise<{ error?: unknown }>): Promise<string | null> {
    try {
      const { error } = await request()
      return error ? errMessage(error) : null
    } catch {
      return t('error.network')
    }
  }

  // Bulk tagging is FREE-FORM only (docs/adr/0050). A client or a
  // project is a per-task move whose client must follow the project,
  // and detaching one is refused outright (TAG_STRUCTURAL_REQUIRED):
  // replaying it blindly over N tasks would leave half the selection
  // moved and half untouched, so the picker below never offers one.
  // Per-row failures are counted, not swallowed — same reporting as
  // bulkApplyState.
  async function bulkApplyTag(add: boolean) {
    const tag = freeFormTags.find((g) => g.id === bulkTag)
    if (!tag) return
    setErr(null)
    let applied = 0
    let skipped = 0
    try {
      for (const tk of tasks.filter((x) => sel.has(x.id))) {
        const why = await settleItem(() =>
          add
            ? api.POST('/tasks/{task_id}/tags', {
                params: { header: workspaceHeader(), path: { task_id: tk.id } },
                body: { tag_id: tag.id },
              })
            : api.DELETE('/tasks/{task_id}/tags/{tag_id}', {
                params: {
                  header: workspaceHeader(),
                  path: { task_id: tk.id, tag_id: tag.id },
                },
              }),
        )
        if (why) skipped += 1
        else applied += 1
      }
      setSel(new Set())
      await loadTasks()
    } finally {
      setBulkMsg(t('tasks.bulkResult', { applied, skipped }))
    }
  }

  // One decision for the whole selection: the person's act an agent cites
  // to close any of them as not to be done (docs/adr/0102).
  async function bulkDecideWontfix() {
    const picked = tasks.filter((x) => sel.has(x.id))
    if (picked.length === 0 || bulkReason.trim() === '') return
    setErr(null)
    let got
    try {
      got = await decideWontfix(
        picked.map((x) => x.id),
        bulkReason,
      )
    } catch {
      setErr(t('error.network'))
      return
    }
    if (got.error) {
      setErr(got.error)
      return
    }
    setBulkReason('')
    setSel(new Set())
    setBulkMsg(t('decision.decided', { n: picked.length }))
  }

  async function bulkDelete() {
    const picked = tasks.filter((x) => sel.has(x.id))
    if (picked.length === 0) return
    if (!window.confirm(t('tasks.confirmDeleteN', { n: picked.length }))) return
    setErr(null)
    let done = 0
    try {
      for (const tk of picked) {
        const why = await settleItem(() =>
          api.POST('/tasks/{task_id}/delete', {
            params: { header: workspaceHeader(), path: { task_id: tk.id } },
            body: { expected_version: tk.version },
          }),
        )
        if (!why) done += 1
      }
      setSel(new Set())
      await loadTasks()
    } finally {
      setBulkMsg(t('tasks.bulkResult', { applied: done, skipped: picked.length - done }))
    }
  }

  // Bulk PATCH on a TaskPatchIn field. ``buildBody`` produces the
  // per-task body so we keep ``expected_version`` aligned with each
  // task's current row. Stops on the first error per row but never
  // bails the whole batch (matches bulkApplyState / bulkApplyTag).
  async function bulkPatch(
    field: 'importance' | 'urgency' | 'due_date' | 'assignee_handle',
    rawValue: string,
  ) {
    const picked = tasks.filter((x) => sel.has(x.id))
    if (picked.length === 0) return
    setErr(null)
    let applied = 0
    let skipped = 0
    let lastErr = ''
    try {
      for (const tk of picked) {
        const body: Record<string, unknown> = { expected_version: tk.version }
        if (field === 'importance' || field === 'urgency') {
          const n = parseInt(rawValue, 10)
          if (!Number.isFinite(n) || n < 1 || n > 5) {
            skipped += 1
            continue
          }
          body[field] = n
        } else if (field === 'due_date') {
          // Empty string clears the due date; otherwise we anchor at
          // local midnight so the date matches the user's calendar day.
          if (rawValue === '') {
            body.due_date = null
          } else {
            const d = new Date(rawValue)
            if (Number.isNaN(d.getTime())) {
              skipped += 1
              continue
            }
            body.due_date = d.toISOString()
          }
        } else {
          body.assignee_handle = rawValue
        }
        const why = await settleItem(() =>
          api.PATCH('/tasks/{task_id}', {
            params: { header: workspaceHeader(), path: { task_id: tk.id } },
            body: body as components['schemas']['TaskPatchIn'],
          }),
        )
        if (why) {
          skipped += 1
          // Keep WHY. Bulk assign is the one surface that submits a
          // free-text handle rather than a picked one, so it is where the
          // server's refusals land (a deactivated principal, an unknown
          // handle). A bare "skipped: 3" tells the user nothing they can
          // act on.
          lastErr = why
        } else applied += 1
      }
      setSel(new Set())
      await loadTasks()
    } finally {
      setBulkMsg(
        lastErr
          ? `${t('tasks.bulkResult', { applied, skipped })}. ${lastErr}`
          : t('tasks.bulkResult', { applied, skipped }),
      )
    }
  }

  async function bulkApplyAssignee() {
    if (!bulkAssigneeHandle) return
    await bulkPatch('assignee_handle', bulkAssigneeHandle.trim())
  }

  async function bulkApplyImportance() {
    if (!bulkImportance) return
    await bulkPatch('importance', bulkImportance)
  }

  async function bulkApplyUrgency() {
    if (!bulkUrgency) return
    await bulkPatch('urgency', bulkUrgency)
  }

  async function bulkApplyDueDate() {
    // Allow explicit clearing: empty due-date input clears the field.
    await bulkPatch('due_date', bulkDueDate)
  }

  async function bulkArchive() {
    const picked = tasks.filter((x) => sel.has(x.id))
    if (picked.length === 0) return
    setErr(null)
    let done = 0
    try {
      for (const tk of picked) {
        const why = await settleItem(() =>
          api.POST('/tasks/{task_id}/archive', {
            params: { header: workspaceHeader(), path: { task_id: tk.id } },
            body: { expected_version: tk.version },
          }),
        )
        if (!why) done += 1
      }
      setSel(new Set())
      await loadTasks()
    } finally {
      setBulkMsg(t('tasks.bulkResult', { applied: done, skipped: picked.length - done }))
    }
  }

  const hiddenStateIds = new Set(
    wfStates.filter((s) => s.is_hidden).map((s) => s.id),
  )
  // Identity facet (Punto 4, ADR-0028): three-way toggle on top of the
  // ``actor:`` DSL atom — broader than ``executor:`` because it matches
  // the badge predicate on the cards (assignee → AI creator → executor
  // fallback). The previous implementation wrote ``executor:llm_agent``,
  // which filtered on assignee identity only and hid MCP-created tasks
  // that were never assigned to an ai_assistant identity (their
  // executor_kind stays at the human column default), so "Bots"
  // returned an empty list even when the cards showed an AI badge.
  const identityFacet: 'all' | 'humans' | 'bots' = /\bactor:bot\b/.test(q)
    ? 'bots'
    : /\bactor:human\b/.test(q)
      ? 'humans'
      : 'all'
  function setIdentityFacet(f: 'all' | 'humans' | 'bots') {
    const stripped = q
      .replace(/\bactor:(bot|human)\b/g, '')
      .replace(/\s+/g, ' ')
      .trim()
    if (f === 'all') {
      setQ(stripped)
      return
    }
    const atom = f === 'humans' ? 'actor:human' : 'actor:bot'
    setQ(stripped ? `${stripped} ${atom}` : atom)
  }
  // Filter DSL: free text matches title or tag name (existing
  // behaviour); ``@tagname`` / ``state:in_progress`` / ``due:today``
  // / ``priority:<=3`` / ``!@done`` / ``A | B`` cover the Todoist-
  // style structured filters. Parser is in lib/taskFilter.
  const ql = q.trim()
  const matched = ql
    ? (() => {
        const filterCtx = {
          tagsById: new Map(
            tags.map((g) => [g.id, { name: g.name, kind: g.kind ?? 'generic' }]),
          ),
          statesById: new Map(
            wfStates.map((s) => [
              s.id,
              { name: s.name, is_terminal: s.is_terminal },
            ]),
          ),
          now: new Date(),
        }
        const pred = parseFilter(ql, filterCtx)
        // ``serverIds`` is null when the query carries no free-text
        // component (only structured atoms): the predicate alone decides.
        // Otherwise a task the server found passes on the structured atoms
        // alone (see the hook above for why the client match is kept
        // beside it).
        if (serverIds === null) return tasks.filter(pred)
        const structured = parseFilter(ql, filterCtx, { freeText: 'ignore' })
        return tasks.filter((t) => pred(t) || (structured(t) && serverIds.has(t.id)))
      })()
    : tasks
  // Focus (sidebar): a client or one project, by the one membership rule
  // (lib/focusScope.ts), additive to the filter.
  const focused = focusActive ? matched.filter((tk) => inFocus(tk.tags)) : matched
  // Date lens (scope + date focus). Two orthogonal axes:
  //   - scope (Today/Week/Month) narrows DATED tasks to the window;
  //   - dateFocus on/off decides whether UNDATED tasks are hidden.
  // So scope=Month + dateFocus=off must show every undated task plus
  // dated tasks whose date falls in the current month (the previous
  // implementation incorrectly hid undated tasks whenever a scope was
  // set, regardless of dateFocus).
  const dateWindow = scopeWindow(scope, new Date())
  const dateLensed =
    !dateWindow && !dateFocus
      ? focused
      : focused.filter((tk) => {
          const d = taskDate(tk)
          if (d === null) {
            // Undated tasks: visible iff date focus is off.
            return !dateFocus
          }
          if (!dateWindow) return true
          return d >= dateWindow[0] && d < dateWindow[1]
        })
  // ``shown`` feeds the kanban (full set; its columns are gated by
  // is_hidden/showHidden). ``listShown`` is the list view's set: in list
  // mode it also drops terminal-state tasks unless ``hideTerminal`` is
  // off. In kanban mode listShown === shown (the gate is view-scoped).
  const shown = dateLensed
  const terminalStateIds = new Set(
    wfStates.filter((s) => s.is_terminal).map((s) => s.id),
  )
  // A pasted code leads with the task it names (lib/codeFirst).
  const listShown = leadByCode(
    view === 'list' && hideTerminal
      ? shown.filter((tk) => !terminalStateIds.has(tk.state_id))
      : shown,
    q,
  )
  const kanbanStates = showHidden
    ? wfStates
    : wfStates.filter((s) => !hiddenStateIds.has(s.id))

  return (
    <section className="card card--wide">
      <h1>{t('tasks.title')}</h1>

      <PinnedTasks tasks={tasks} />
      <RecentTasks tasks={focused} />

      <form onSubmit={(e) => void onCreate(e)} className="quickadd">
        <input
          required
          placeholder={t('tasks.quickAdd')}
          value={title}
          onChange={(e) => setTitle(e.target.value)}
          className="quickadd__title"
        />
        <label>
          {t('tasks.due')}
          <input
            type="date"
            value={due}
            onChange={(e) => setDue(e.target.value)}
          />
        </label>
        <label>
          {t('tasks.client')}
          <select
            value={clientId}
            onChange={(e) => onPickClient(e.target.value)}
            required
          >
            {/* Disabled placeholder only while clients are still
                loading; the useEffect above pre-selects the default
                Personal client as soon as the list arrives, so this
                row disappears on first render after load. */}
            {!clientId && (
              <option value="" disabled>
                …
              </option>
            )}
            {clients.map((c) => (
              <option key={c.id} value={c.id}>
                {c.name}
              </option>
            ))}
          </select>
        </label>
        <label>
          {t('tasks.project')}
          <select
            value={quickProjectId}
            onChange={(e) => onPickProject(e.target.value)}
            required={!ofDefaultClient}
            aria-describedby="quickadd-project"
          >
            <option value="">
              {ofDefaultClient ? t('tasks.noProject') : t('tasks.chooseProject')}
            </option>
            {projects.map((p) => (
              <option key={p.id} value={p.id}>
                {p.name}
              </option>
            ))}
          </select>
        </label>
        <button type="submit" disabled={busy || !title.trim()}>
          {busy ? t('tasks.saving') : t('tasks.create')}
        </button>
        <button
          type="button"
          className="btn--ghost"
          disabled={busy || !title.trim()}
          onClick={(e) => {
            // Not a submit, so what the form still needs is asked for here.
            if (!e.currentTarget.form?.reportValidity()) return
            void onCreate(
              // synthesize the FormEvent shape onCreate expects so
              // we don't duplicate the body. preventDefault is a no-op
              // on a synthetic click but the function calls it
              // unconditionally.
              { preventDefault: () => undefined } as FormEvent,
              true,
            )
          }}
          title={t('tasks.createAndOpenHint')}
        >
          {t('tasks.createAndOpen')}
        </button>
      </form>
      <SimilarExisting kind="task" id={createdId} />
      <p className="hint">
        <span id="quickadd-project">
          {client &&
            !ofDefaultClient &&
            !quickProjectId &&
            t(projects.length ? 'tasks.projectNeeded' : 'tasks.projectMissing', {
              client: client.name,
            })}
        </span>{' '}
        {t('tasks.cpManaged')}{' '}
        <Link to="/clients">{t('cp.nav')}</Link>
      </p>

      <div className="row">
        <input
          placeholder={t('tasks.search')}
          title={t('tasks.searchHint')}
          value={q}
          onChange={(e) => setQ(e.target.value)}
          style={{ flex: 1, minWidth: '12rem' }}
        />
        {searching && (
          <span
            className="hint"
            aria-live="polite"
            title={t('tasks.searchingHint')}
          >
            {t('tasks.searching')}
          </span>
        )}
        <div
          className="viewtabs"
          role="radiogroup"
          aria-label={t('tasks.identityFacet')}
        >
          {(['all', 'humans', 'bots'] as const).map((f) => (
            <button
              type="button"
              key={f}
              role="radio"
              aria-checked={identityFacet === f}
              className={
                'viewtabs__tab' +
                (identityFacet === f ? ' viewtabs__tab--active' : '')
              }
              onClick={() => setIdentityFacet(f)}
              title={t(`tasks.identity.${f}Hint`)}
            >
              {t(`tasks.identity.${f}`)}
            </button>
          ))}
        </div>
        <div
          className="filterbar__group"
          role="group"
          aria-label={t('tasks.scope.label')}
        >
          <div
            className="viewtabs"
            role="radiogroup"
            aria-label={t('tasks.scope.label')}
          >
            {SCOPES.map((s) => (
              <button
                key={s}
                type="button"
                role="radio"
                aria-checked={scope === s}
                className={
                  'viewtabs__tab' + (scope === s ? ' viewtabs__tab--active' : '')
                }
                onClick={() => setScope(s)}
              >
                {t(`tasks.scope.${s}`)}
              </button>
            ))}
          </div>
          <Toggle
            on={dateFocus}
            onChange={() => setDateFocus((v) => !v)}
            title={t('tasks.dateFocusHint')}
          >
            {t('tasks.dateFocus')}
          </Toggle>
          {view === 'kanban' && (
            <Toggle
              on={showHidden}
              onChange={() => setShowHidden((v) => !v)}
            >
              {t('tasks.showHidden')}
            </Toggle>
          )}
          {view === 'list' && (
            <Toggle
              on={hideTerminal}
              onChange={() => setHideTerminal((v) => !v)}
            >
              {t('tasks.hideTerminal')}
            </Toggle>
          )}
        </div>
        <div className="viewtabs" role="tablist" aria-label={t('tasks.viewSwitch')}>
          <button
            type="button"
            role="tab"
            aria-selected={view === 'kanban'}
            className={
              'viewtabs__tab' +
              (view === 'kanban' ? ' viewtabs__tab--active' : '')
            }
            onClick={() => setView('kanban')}
          >
            {t('tasks.viewKanban')}
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={view === 'list'}
            className={
              'viewtabs__tab' +
              (view === 'list' ? ' viewtabs__tab--active' : '')
            }
            onClick={() => setView('list')}
          >
            {t('tasks.viewList')}
          </button>
        </div>
      </div>
      {tags.length > 0 && (
        <div className="filterbar__tags">
          {/* Closed by default: the grid measured 197px, on a page where the
              board started 673px down a 693px viewport even after the recent
              widget was collapsed. It is the last block between the user and
              the thing they came for.

              The ACTIVE filter stays in the header whether the grid is open
              or shut, and clearing it does not need the grid. A collapsed
              filter that hides what it is filtering by is the worse bug: a
              list missing rows for a reason nobody can see. */}
          <div className="filterbar__tagshead">
            <button
              type="button"
              className="filterbar__tagstoggle"
              aria-expanded={tagsOpen}
              onClick={() => setTagsOpen(!tagsOpen)}
            >
              <span aria-hidden="true">{tagsOpen ? '▾' : '▸'}</span>{' '}
              {t('tasks.filterByTagLabel')}
            </button>
            {activeTag && (
              <button
                type="button"
                className="filterbar__tagsactive"
                title={t('tasks.filterClear')}
                onClick={() => setFilter(() => '')}
              >
                <TagChip
                  name={activeTag.name}
                  color={activeTag.color}
                  kind={activeTag.kind}
                />
                <span aria-hidden="true">✕</span>
                <span className="sr-only">{t('tasks.filterClear')}</span>
              </button>
            )}
          </div>
          {tagsOpen && (
            <TagPickerGrid
              tags={tags}
              selected={filter ? [filter] : []}
              // Single-select: clicking the active chip clears the filter,
              // clicking another swaps it. Matches /notes' fTag behaviour
              // and the backend's single ``tag_id`` query param.
              onToggle={(id) => setFilter((cur) => (cur === id ? '' : id))}
              searchable={tags.length > 20}
            />
          )}
        </div>
      )}

      {err && <p className="err">{err}</p>}
      {bulkMsg && <p className="ok">{bulkMsg}</p>}

      {listShown.length > 0 && (
        <div
          className="filterbar__bulk"
          role="group"
          aria-label={t('tasks.bulkSection')}
        >
          <span className="filterbar__bulk-label">
            {t('tasks.bulkSection')}
          </span>
          {(() => {
            const allOn = sel.size > 0 && listShown.every((x) => sel.has(x.id))
            return (
              <Toggle
                on={allOn}
                onChange={() => setSel(allOn ? new Set() : new Set(listShown.map((x) => x.id)))}
              >
                {t('tasks.selectAll')}
              </Toggle>
            )
          })()}
          {sel.size > 0 && (
            <>
              <span className="muted">
                {t('tasks.selected', { n: sel.size })}
              </span>
              <select
                value={bulkTarget ? bulkState : ''}
                onChange={(e) => setBulkState(e.target.value)}
                aria-label={t('tasks.bulkState')}
                aria-describedby="tasks-bulk-refusals"
                disabled={bulkTargets.length === 0}
              >
                <option value="">{t('tasks.bulkState')}</option>
                {bulkTargets.map((s) => (
                  <option key={s.id} value={s.id}>
                    {s.name}
                  </option>
                ))}
              </select>
              {evidenceOf(bulkTarget) === 'person_decision' && (
                <input
                  value={bulkCloseReason}
                  onChange={(e) => setBulkCloseReason(e.target.value)}
                  placeholder={t('taskMove.decideReason')}
                  aria-label={t('taskMove.decideReason')}
                />
              )}
              <button
                type="button"
                className="btn--sm"
                disabled={
                  !bulkTarget ||
                  (evidenceOf(bulkTarget) === 'person_decision' &&
                    bulkCloseReason.trim() === '')
                }
                onClick={() => void bulkApplyState()}
              >
                {evidenceOf(bulkTarget) === 'person_decision'
                  ? t('taskMove.decideAndClose', { state: bulkTarget?.name ?? '' })
                  : t('tasks.bulkApply')}
              </button>
              {bulkReachable.length === 0 && (
                <span className="hint">{t('taskMove.bulkMixed')}</span>
              )}
              {bulkByDuplicate && (
                <span className="hint">
                  {t('taskMove.bulkDuplicate', { state: bulkByDuplicate.name })}
                </span>
              )}
              <select
                value={bulkTag}
                onChange={(e) => setBulkTag(e.target.value)}
                aria-label={t('tasks.bulkTagPick')}
              >
                <option value="">{t('tasks.bulkTagPick')}</option>
                {freeFormTags.map((g) => (
                  <option key={g.id} value={g.id}>
                    {g.name}
                  </option>
                ))}
              </select>
              <button
                type="button"
                className="btn--sm"
                onClick={() => void bulkApplyTag(true)}
              >
                {t('tasks.bulkAddTag')}
              </button>
              <button
                type="button"
                className="btn--ghost btn--sm"
                onClick={() => void bulkApplyTag(false)}
              >
                {t('tasks.bulkRemoveTag')}
              </button>
              <input
                type="text"
                value={bulkAssigneeHandle}
                onChange={(e) => setBulkAssigneeHandle(e.target.value)}
                placeholder={t('tasks.bulkAssigneePlaceholder')}
                aria-label={t('tasks.bulkAssignee')}
                className="filterbar__bulk-input"
              />
              <button
                type="button"
                className="btn--sm"
                onClick={() => void bulkApplyAssignee()}
              >
                {t('tasks.bulkAssign')}
              </button>
              <select
                value={bulkImportance}
                onChange={(e) => setBulkImportance(e.target.value)}
                aria-label={t('tasks.bulkImportance')}
              >
                <option value="">{t('tasks.bulkImportance')}</option>
                {[1, 2, 3, 4, 5].map((n) => (
                  <option key={n} value={String(n)}>
                    {n}
                  </option>
                ))}
              </select>
              <button
                type="button"
                className="btn--sm"
                onClick={() => void bulkApplyImportance()}
              >
                {t('tasks.bulkApply')}
              </button>
              <select
                value={bulkUrgency}
                onChange={(e) => setBulkUrgency(e.target.value)}
                aria-label={t('tasks.bulkUrgency')}
              >
                <option value="">{t('tasks.bulkUrgency')}</option>
                {[1, 2, 3, 4, 5].map((n) => (
                  <option key={n} value={String(n)}>
                    {n}
                  </option>
                ))}
              </select>
              <button
                type="button"
                className="btn--sm"
                onClick={() => void bulkApplyUrgency()}
              >
                {t('tasks.bulkApply')}
              </button>
              <input
                type="date"
                value={bulkDueDate}
                onChange={(e) => setBulkDueDate(e.target.value)}
                aria-label={t('tasks.bulkDueDate')}
              />
              <button
                type="button"
                className="btn--sm"
                onClick={() => void bulkApplyDueDate()}
              >
                {t('tasks.bulkSetDueDate')}
              </button>
              <button
                type="button"
                className="btn--ghost btn--sm"
                onClick={() => void bulkArchive()}
              >
                {t('tasks.bulkArchive')}
              </button>
              <input
                value={bulkReason}
                onChange={(e) => setBulkReason(e.target.value)}
                placeholder={t('decision.bulkReason')}
                aria-label={t('decision.bulkReason')}
              />
              <button
                type="button"
                className="btn--sm"
                disabled={bulkReason.trim() === ''}
                onClick={() => void bulkDecideWontfix()}
              >
                {t('decision.bulkDecide')}
              </button>
              <button
                type="button"
                className="btn--danger btn--sm"
                onClick={() => void bulkDelete()}
              >
                {t('tasks.bulkDelete')}
              </button>
            </>
          )}
          {/* Outside the selection's controls: the tasks a bulk move could
              not move stay selected, and their reasons stay here. */}
          <ul
            id="tasks-bulk-refusals"
            className={bulkRefusals.length ? "err statemove__bulkrefusals" : "statemove__bulkrefusals"}
            aria-live="polite"
          >
            {bulkRefusals.map((r, i) => (
              <li key={i}>{r}</li>
            ))}
          </ul>
        </div>
      )}

      <WaitingForPerson refresh={tasks.length} />
      {leasesCapped && <p className="hint">{t('tasks.heldTruncated')}</p>}
      <SessionsSummary />

      {loading ? (
        <p className="hint" role="status" aria-live="polite">
          {t('common.loading')}
        </p>
      ) : view === 'kanban' ? (
        <TaskKanban
          tasks={shown}
          states={kanbanStates}
          graph={graph}
          moves={moves}
          possessions={possessions}
          snippets={commentSnippets}
        />
      ) : listShown.length === 0 ? (
        <p className="hint">{t('tasks.none')}</p>
      ) : (
        <ul className="list tasklist">
          {listShown.map((tk) => {
            const score = tk.importance * tk.urgency
            return (
              <li
                key={tk.id}
                className={'taskrow' + (commentSnippets.has(tk.id) ? ' taskrow--snippet' : '')}
              >
                {/* The label is the hit area: on a touch screen it is a
                    36px square around a box that stays the size of the
                    other checkboxes, so the row does not move. */}
                <label className="taskrow__selhit">
                  <input
                    type="checkbox"
                    className="taskrow__sel"
                    checked={sel.has(tk.id)}
                    onChange={() => toggleSel(tk.id)}
                    aria-label={t('tasks.select')}
                  />
                </label>
                <Link to={`/tasks/${tk.id}`} className="taskrow__title">
                  {tk.title}
                </Link>
                <span
                  className={`taskrow__tags${
                    (tk.tags ?? []).length > LIST_TAGS_SHOWN ? ' taskrow__tags--more' : ''
                  }`}
                >
                  {(tk.tags ?? []).slice(0, LIST_TAGS_SHOWN).map((g) => (
                    <TagChip key={g.id} name={g.name} color={g.color} kind={g.kind} />
                  ))}
                  {(tk.tags ?? []).length > LIST_TAGS_SHOWN ? (
                    (() => {
                      const rest = (tk.tags ?? []).slice(LIST_TAGS_SHOWN)
                      const label = t('tasks.moreTags', {
                        n: rest.length,
                        names: rest.map((g) => g.name).join(', '),
                      })
                      return (
                        <span className="chip chip--more" title={label} aria-label={label}>
                          +{rest.length}
                        </span>
                      )
                    })()
                  ) : null}
                </span>
                <span className="taskrow__meta">
                  <span className="taskrow__sep" aria-hidden="true" />
                  {/* Who, in the status cluster and not inside the title link: in
                      the link the badge came first and split the title in two on
                      a phone ("someone-long-handle Preparare / demo per ..."). */}
                  <span className="taskrow__who">
                    {tk.assignee_kind ? (
                      <IdentityBadge
                        kind={tk.assignee_kind}
                        handle={tk.assignee_handle ?? null}
                      />
                    ) : tk.created_by_kind === 'ai_assistant' ||
                      tk.created_by_kind === 'mcp_token' ? (
                      // Created by an AI agent (identity-bound or bare
                      // MCP token); badge is always bot, label comes from
                      // ai_assistants.label OR agent_tokens.name.
                      <IdentityBadge
                        kind={tk.created_by_kind}
                        handle={tk.created_by_handle ?? null}
                        label={tk.created_by_label ?? null}
                        title={t('tasks.aiCreatedTitle', {
                          handle:
                            tk.created_by_label ?? tk.created_by_handle ?? '',
                        })}
                      />
                    ) : tk.executor_kind === 'llm_agent' ? (
                      // Unassigned but routed to the bot pool: keep the
                      // legacy aibadge marker (no handle to show).
                      <span className="aibadge" title={t('tasks.aiTitle')}>
                        {t('tasks.aiBadge')}
                      </span>
                    ) : null}
                  </span>
                  {tk.start_at && tk.duration_minutes ? (
                    <span
                      className="muted"
                      title={t('tasks.eventTitle', {
                        when: fmtDateTime(tk.start_at),
                        minutes: tk.duration_minutes,
                      })}
                    >
                      🕒 {formatDate(tk.start_at, {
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
                      📅 {tk.due_date}
                    </span>
                  ) : null}
                  {/* Leading the status cluster, immediately before the
                      priority chip, which is exactly where the kanban
                      card puts it: the geometry differs between the two
                      views but the reading order does not, so the eye
                      learns one place. It sits here rather than beside
                      the title because the title is what the list is
                      read FOR -- a chip between the title and its tags
                      took a fifth of the line and truncated the one
                      thing nobody can infer. */}
                  <WaitBadge holds={tk.held_back_by} />
                  <LeaseBadge possession={possessions.get(tk.id)} />
                  <PriorityChip priority={tk.priority} score={score} />
                  {graph.stateById.has(tk.state_id) ? (
                    <TaskStateControl
                      className="taskrow__state"
                      task={tk}
                      graph={graph}
                      moves={moves}
                    />
                  ) : (
                    <span className="muted">{tk.state}</span>
                  )}
                  <span className="taskrow__actions">
                    <TaskQuickActions id={tk.id} tags={tk.tags} />
                  </span>
                </span>
                {commentSnippets.has(tk.id) && (
                  <SearchSnippet
                    className="taskrow__snippet"
                    snippet={commentSnippets.get(tk.id)!}
                  />
                )}
              </li>
            )
          })}
        </ul>
      )}
    </section>
  )
}
