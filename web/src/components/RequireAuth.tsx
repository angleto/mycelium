import { useEffect } from 'react'
import { Navigate, Outlet, useLocation, useNavigate } from 'react-router-dom'
import { getSession, switchWorkspace } from '../auth/session'
import { useSession } from '../auth/useSession'
import { reloadWorkspaces } from '../auth/useWorkspaces'
import { returnToFrom } from '../lib/returnTo'

/** Opens a link in the workspace it names (``?workspace=<id>``: every link a
 * notification carries, to a task, a session or a decision), and says whether
 * it is still doing so: until then no page is mounted, so none reads the
 * workspace that happened to be active.
 *
 * Here, once for every route. The decision page had this rule alone, and the
 * links to a session and to a task opened in the active workspace, where the
 * thing they name does not exist (task 8559f395).
 *
 * The parameter is spent on arrival. Left in the address, it would bring back
 * a person who then picks another workspace. */
function useLinkedWorkspace(signedIn: boolean): boolean {
  const location = useLocation()
  const navigate = useNavigate()
  const { pathname, search, hash, state } = location
  const linked = signedIn ? new URLSearchParams(search).get('workspace') : null
  useEffect(() => {
    if (linked === null) return
    if (linked && linked !== getSession()?.workspaceId) {
      switchWorkspace(linked)
      // A workspace that is not theirs: the roster moves them back to one
      // that is, rather than leaving every request refused.
      void reloadWorkspaces()
    }
    const rest = new URLSearchParams(search)
    rest.delete('workspace')
    navigate({ pathname, search: rest.toString(), hash }, { replace: true, state })
  }, [linked, pathname, search, hash, state, navigate])
  return linked !== null
}

export function RequireAuth() {
  const session = useSession()
  const location = useLocation()
  const arriving = useLinkedWorkspace(session !== null)
  // The address that was refused, carried to the login form so it can
  // put the person back on it. Not a convenience: a route whose QUERY is
  // the request -- /settings/extension?state=&id=, which is how the
  // browser extension asks for a credential -- is destroyed rather than
  // postponed when the detour forgets where it came from. See
  // lib/returnTo.ts.
  if (!session)
    return <Navigate to="/login" replace state={{ returnTo: returnToFrom(location) }} />
  if (arriving) return null
  // Keyed by workspace on purpose (task 805a569c). Switching workspace is an
  // in-app context switch, not a reload (auth/session.setActiveWorkspace only
  // rewrites the session and emits), so without this every component below
  // keeps the previous tenant's fetched rows -- project lists, tag catalogues,
  // client-search results -- until its own refetch lands, and indefinitely if
  // that refetch fails. Remounting the authenticated subtree makes tenant data
  // outliving its tenant unrepresentable, instead of leaving each component to
  // remember to clear itself.
  return <Outlet key={session.workspaceId} />
}
