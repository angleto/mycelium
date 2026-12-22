import {
  createContext,
  useCallback,
  useContext,
  useMemo,
  useState,
  type ReactNode,
} from 'react'

import { lastWorkspaceId } from '../auth/session'
import { useSession } from '../auth/useSession'
import { carriesAny, type PinScope } from './focusScope'

// Focus mode: narrow the project-scoped views (Notes, Tasks) to one
// CLIENT (all its projects) and, optionally, to a single project
// within it. Distraction-free, low-click.
//
// The sidebar owns the client→projects data, so it pushes the
// selected client's project-tag ids via setClientProjectIds; consumers
// read `inFocus` (the membership rule of lib/focusScope.ts applied to
// the focus), or `scopeTagIds` to hand the same scope to the server, and
// `active`.
//
// TENANCY. A focus is a property of the ACTIVE WORKSPACE, not of the
// browser. A client/project tag id only means anything inside the
// workspace it was picked in: carried into another one it names nothing,
// so every scoped view filters down to empty while the picker still
// shows the previous tenant's client name (task 805a569c). Two things
// make that unrepresentable rather than merely unlikely:
//
//   - the record is persisted under a per-workspace key, so a reload
//     rehydrates the focus of the workspace you are actually in;
//   - the state is REMOUNTED when the workspace id changes, because
//     switching workspace is an in-app context switch and not a reload
//     (auth/session.setActiveWorkspace), so nothing here would otherwise
//     be re-read.
//
// Signing out lands on the anonymous key, which persists nothing: the
// next account on this browser inherits no selection.
const KEY = 'mycelium-focus'

// The pre-805a569c layout: three flat keys holding ONE selection shared
// by every workspace. Folded into the workspace they were picked in and
// removed, so another tenant's client name does not sit in localStorage
// for good.
const LEGACY_CLIENT = 'mycelium-focus-client'
const LEGACY_PROJECT = 'mycelium-focus-project'
const LEGACY_NAME = 'mycelium-focus-client-name'

// The client NAME travels with the id in one record on purpose. It used
// to live in its own key written by the sidebar, which let a name and an
// id from two different workspaces coexist and be rendered together.
type Rec = { clientId: string; clientName: string; projectId: string }

const EMPTY: Rec = { clientId: '', clientName: '', projectId: '' }

function recordKey(wsId: string): string {
  return `${KEY}:${wsId}`
}

function load(wsId: string): Rec {
  if (!wsId) return EMPTY
  try {
    const raw = localStorage.getItem(recordKey(wsId))
    if (!raw) return EMPTY
    const v = JSON.parse(raw) as Partial<Rec>
    return {
      clientId: typeof v.clientId === 'string' ? v.clientId : '',
      clientName: typeof v.clientName === 'string' ? v.clientName : '',
      projectId: typeof v.projectId === 'string' ? v.projectId : '',
    }
  } catch {
    return EMPTY
  }
}

function save(wsId: string, rec: Rec): void {
  if (!wsId) return
  if (!rec.clientId && !rec.projectId) localStorage.removeItem(recordKey(wsId))
  else localStorage.setItem(recordKey(wsId), JSON.stringify(rec))
}

function migrateLegacy(): void {
  try {
    const clientId = localStorage.getItem(LEGACY_CLIENT)
    const projectId = localStorage.getItem(LEGACY_PROJECT)
    const clientName = localStorage.getItem(LEGACY_NAME)
    if (clientId === null && projectId === null && clientName === null) return
    // The last active workspace is the one the selection was made in:
    // it is what the old flat keys were implicitly scoped to.
    const wsId = lastWorkspaceId() ?? ''
    if (wsId && (clientId || projectId)) {
      save(wsId, {
        clientId: clientId ?? '',
        clientName: clientName ?? '',
        projectId: projectId ?? '',
      })
    }
    localStorage.removeItem(LEGACY_CLIENT)
    localStorage.removeItem(LEGACY_PROJECT)
    localStorage.removeItem(LEGACY_NAME)
  } catch {
    // A browser that refuses localStorage simply starts unfocused.
  }
}

migrateLegacy()

const PIN_SCOPES: readonly PinScope[] = ['focus', 'client', 'all']
const PIN_KEY = 'mycelium-pin-scope'

function loadPinScope(wsId: string): PinScope {
  if (!wsId) return 'focus'
  try {
    const raw = localStorage.getItem(`${PIN_KEY}:${wsId}`)
    if (raw === null) return 'focus'
    const v = PIN_SCOPES.find((s) => s === raw)
    if (v) return v
    // A value this build does not know is dropped rather than read as one
    // of the three: it was written by no version of this code, so nothing
    // the person chose is lost, and the absent default applies.
    localStorage.removeItem(`${PIN_KEY}:${wsId}`)
  } catch {
    // A browser that refuses localStorage starts on the default.
  }
  return 'focus'
}

function savePinScope(wsId: string, s: PinScope): void {
  if (!wsId) return
  try {
    localStorage.setItem(`${PIN_KEY}:${wsId}`, s)
  } catch {
    // Not persisted; the choice still holds for this page's life.
  }
}

type FocusCtx = {
  clientId: string
  projectId: string
  // Human-readable names of the active focus, for surfacing what the
  // current scope IS (e.g. the advisory "Scoped to …" chip). The client
  // name is stored with its id; the project name is derived by the
  // sidebar, which owns the project list.
  clientName: string
  projectName: string
  // The tags an item must carry one of to be in the focus (see carriesAny):
  // a project focus is that project's tag; a client focus is the client tag
  // PLUS its project tags, so it scopes even before the project list loads
  // and also catches items tagged with the client but no project. Empty
  // when no focus is active.
  scopeTagIds: string[]
  // Whether an item with these tags is shown under the focus: always when
  // no focus is active.
  inFocus: (tags: readonly { id: string }[] | null | undefined) => boolean
  active: boolean
  // The pinned lists' breadth. `pinScope` is the EFFECTIVE one, what the
  // lists show; `pinScopes` the distinct ones the icon cycles through, in
  // order. Without a focus every breadth is the same list, so there is only
  // 'all'; under a client focus with no project, 'focus' and 'client' are
  // the same list, so 'client' is left out. `pinScopeTagIds` is null when
  // the lists are not narrowed.
  pinScope: PinScope
  pinScopes: readonly PinScope[]
  pinScopeTagIds: string[] | null
  setPinScope: (s: PinScope) => void
  setClient: (id: string, name: string) => void
  setProject: (id: string) => void
  // Client and project in ONE write, for "focus on this task/note": two
  // calls would be two renders, and the first (setClient) is defined to
  // drop the project, so the views would flash the whole client first.
  setFocus: (clientId: string, clientName: string, projectId: string) => void
  // Back to every client: the one way out of focus mode.
  clear: () => void
  setClientProjectIds: (ids: string[]) => void
  setProjectName: (name: string) => void
}

const Ctx = createContext<FocusCtx>({
  clientId: '',
  projectId: '',
  clientName: '',
  projectName: '',
  scopeTagIds: [],
  inFocus: () => true,
  active: false,
  pinScope: 'all',
  pinScopes: ['all'],
  pinScopeTagIds: null,
  setPinScope: () => {},
  setClient: () => {},
  setProject: () => {},
  setFocus: () => {},
  clear: () => {},
  setClientProjectIds: () => {},
  setProjectName: () => {},
})

export function FocusProvider({ children }: { children: ReactNode }) {
  const wsId = useSession()?.workspaceId ?? ''
  // The key is the whole tenancy guarantee: the state below IS one
  // workspace's focus, so it must not outlive that workspace.
  return (
    <FocusState key={wsId} wsId={wsId}>
      {children}
    </FocusState>
  )
}

function FocusState({ wsId, children }: { wsId: string; children: ReactNode }) {
  const [rec, setRec] = useState<Rec>(() => load(wsId))
  const [clientProjectIds, setCPIds] = useState<string[]>([])
  const [projectName, setPName] = useState('')
  const [storedPinScope, setStoredPinScope] = useState<PinScope>(() => loadPinScope(wsId))

  const { clientId, clientName, projectId } = rec

  const write = useCallback(
    (next: Rec) => {
      save(wsId, next)
      setRec(next)
    },
    [wsId],
  )
  // The name is written with the id, never separately: the two cannot
  // disagree, and clearing the client clears both.
  const setClient = useCallback(
    (id: string, name: string) =>
      // Changing client invalidates any project narrowing.
      write({ clientId: id, clientName: id ? name : '', projectId: '' }),
    [write],
  )
  const setProject = useCallback(
    (id: string) => write({ ...rec, projectId: id }),
    [write, rec],
  )
  const setFocus = useCallback(
    (cid: string, cname: string, pid: string) =>
      write(cid ? { clientId: cid, clientName: cname, projectId: pid } : EMPTY),
    [write],
  )
  const clear = useCallback(() => write(EMPTY), [write])
  const setPinScope = useCallback(
    (next: PinScope) => {
      savePinScope(wsId, next)
      setStoredPinScope(next)
    },
    [wsId],
  )

  const value = useMemo<FocusCtx>(() => {
    const active = !!clientId || !!projectId
    const clientScope = clientId ? [clientId, ...clientProjectIds] : []
    const scopeTagIds = projectId ? [projectId] : clientScope
    const inFocus = (tags: readonly { id: string }[] | null | undefined) =>
      !active || carriesAny(tags, scopeTagIds)
    // A breadth is offered only where it gives a list the others do not.
    // 'client' differs from 'focus' only when a project narrows the focus
    // inside a known client; without a focus all three are every pin.
    const pinScopes: readonly PinScope[] = !active
      ? ['all']
      : projectId && clientId
        ? ['focus', 'client', 'all']
        : ['focus', 'all']
    // The stored choice is kept as it is (changing the focus does not reset
    // it) and read through what the focus allows: a stored 'client' under a
    // client focus IS the focus list, so it shows as 'focus'.
    const pinScope: PinScope = pinScopes.includes(storedPinScope)
      ? storedPinScope
      : pinScopes[0]
    const pinScopeTagIds =
      pinScope === 'all' ? null : pinScope === 'client' ? clientScope : scopeTagIds
    return {
      clientId,
      projectId,
      clientName,
      projectName,
      scopeTagIds,
      inFocus,
      active,
      pinScope,
      pinScopes,
      pinScopeTagIds,
      setPinScope,
      setClient,
      setProject,
      setFocus,
      clear,
      setClientProjectIds: setCPIds,
      setProjectName: setPName,
    }
  }, [
    clientId,
    projectId,
    clientName,
    projectName,
    clientProjectIds,
    storedPinScope,
    setPinScope,
    setClient,
    setProject,
    setFocus,
    clear,
  ])

  return <Ctx.Provider value={value}>{children}</Ctx.Provider>
}

// Colocated with the provider on purpose (one small focus module).
// eslint-disable-next-line react-refresh/only-export-components
export function useFocus(): FocusCtx {
  return useContext(Ctx)
}
