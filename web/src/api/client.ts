import createClient, { type Middleware } from 'openapi-fetch'
import {
  clearSession,
  getSession,
  getWorkspaceRole,
  isAdminMode,
  lastWorkspaceId,
  setSession,
  takeStoredTokens,
  updateSessionTokens,
} from '../auth/session'
import i18n from '../i18n'
import { initialWorkspaceId } from '../lib/workspaceChoice'
import {
  SEARCH_CLICK_PATH,
  type SearchClickEvent,
  type components,
  errMessage as sharedErrMessage,
  type paths,
  searchClickBody,
} from '../shared'

/** Runs ``work`` when every other turn asked for before it has ended, whichever
 * tab asked. The tabs share one session, and the server takes a refresh token
 * that comes twice for a copied one and ends the session (services/auth.py):
 * two tabs renewing together would sign the person out. The browser gives the
 * turn on when the tab that has it is closed or crashes.
 *
 * ``navigator.locks`` is there only in a secure context. Without it (plain
 * http from another machine) the turns are of this tab alone: two tabs that
 * renew at the same instant have to sign in again, two that renew one after
 * the other do not, since each reads what the other stored. */
let lastTurn: Promise<unknown> = Promise.resolve()
function inTurn<T>(work: () => Promise<T>): Promise<T> {
  if (navigator.locks) return navigator.locks.request('mycelium.session', work)
  const turn = lastTurn.then(work)
  lastTurn = turn.catch(() => undefined)
  return turn
}

/** A token to send again what was refused with ``refused``, or null when there
 * is none to have. ``renewed`` is false for one somebody else renewed, another
 * request of this tab or another tab: it may have expired since. The session
 * is dropped here, and only when the server refused to renew it. No answer (the
 * network, a 502 while the server restarts, a 429) leaves it as it is, for the
 * next request to renew: if the server had spent the token before its answer
 * was lost, that one is refused and the person signs in again. */
async function currentToken(refused: string): Promise<{ token: string; renewed: boolean } | null> {
  return inTurn(async () => {
    const s = takeStoredTokens()
    if (!s) return null
    if (s.token !== refused) return { token: s.token, renewed: false }
    if (!s.refreshToken) {
      clearSession()
      return null
    }
    try {
      const res = await fetch('/api/auth/refresh', {
        method: 'POST',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify({ refresh_token: s.refreshToken }),
      })
      if (getSession()?.refreshToken !== s.refreshToken) return null
      if (!res.ok) {
        if (res.status < 500 && res.status !== 429) clearSession()
        return null
      }
      const data = (await res.json()) as { token: string; refresh_token: string }
      updateSessionTokens(data.token, data.refresh_token)
      return { token: data.token, renewed: true }
    } catch {
      return null
    }
  })
}

/** What ``send`` answers with a current token, or ``response``, the 401 given
 * to ``refused``, when there is none. */
async function sentAgain(
  refused: string,
  response: Response,
  send: (token: string) => Promise<Response>,
): Promise<Response> {
  const first = await currentToken(refused)
  if (!first) return response
  const answer = await send(first.token)
  if (answer.status !== 401 || first.renewed) return answer
  const second = await currentToken(first.token)
  return second ? send(second.token) : answer
}

function applyAuthHeaders(headers: Headers, token: string): void {
  headers.set('Authorization', `Bearer ${token}`)
  if (isAdminMode()) headers.set('X-Admin-Mode', '1')
  const wr = getWorkspaceRole()
  if (wr) headers.set('X-Workspace-Role', wr)
  headers.set('Accept-Language', i18n.language)
}

// Authorization is the HTTPBearer scheme (injected here, not a typed
// param). Accept-Language drives the backend i18n catalog so error
// `detail` comes back localized. X-Workspace-Id is a typed per-call
// parameter (see workspaceHeader).
//
// On 401 the middleware tries one refresh and replays the original
// request transparently; only if refresh fails do we drop the
// session and let RequireAuth route to /login. The refresh path
// itself is /auth/refresh (NoAuthMiddleware) so it can't loop.

// Routes that take a credential of their own. Their 401 is about what was
// sent (a wrong password, a used link), never about the open session.
const TAKES_CREDENTIALS: ReadonlySet<string> = new Set<keyof paths>([
  '/auth/login',
  '/auth/login-mfa',
  '/auth/verify-email',
  '/auth/reset-password',
])

// A copy of each request, made before it is sent: sending reads the body, and
// a body once read cannot be sent again.
const replays = new WeakMap<Request, Request>()

const authMiddleware: Middleware = {
  onRequest({ request, schemaPath }) {
    const s = getSession()
    if (s) request.headers.set('Authorization', `Bearer ${s.token}`)
    if (s && isAdminMode()) request.headers.set('X-Admin-Mode', '1')
    const wr = s ? getWorkspaceRole() : ''
    if (wr) request.headers.set('X-Workspace-Role', wr)
    request.headers.set('Accept-Language', i18n.language)
    if (s && !TAKES_CREDENTIALS.has(schemaPath)) replays.set(request, request.clone())
    return request
  },
  async onResponse({ request, response }) {
    const replay = replays.get(request)
    if (response.status !== 401 || !replay || !getSession()) return response
    // Avoid recursion: a 401 on /auth/refresh itself means the
    // refresh token is dead — drop session immediately.
    if (new URL(request.url).pathname.endsWith('/auth/refresh')) {
      clearSession()
      return response
    }
    const refused = (request.headers.get('Authorization') ?? '').replace('Bearer ', '')
    return sentAgain(refused, response, (token) => {
      const headers = new Headers(replay.headers)
      applyAuthHeaders(headers, token)
      return fetch(new Request(replay.clone(), { headers }))
    })
  },
}

/** The code of a refusal the server did not word: a non-2xx answer whose
 *  body is empty or is not the server's envelope (a proxy's 502 page, a
 *  gateway timeout with ``Content-Length: 0``). ``params.status`` names
 *  the HTTP status. */
export const UNWORDED_CODE = 'http.unworded'

/** Whether a parsed body is the server's error envelope: the domain's
 *  ``{code, detail, params?, correlation_id}`` (api/src/mycelium_api/app.py)
 *  or FastAPI's own ``{detail}``. */
function isEnvelope(body: unknown): boolean {
  return (
    body !== null &&
    typeof body === 'object' &&
    !Array.isArray(body) &&
    (typeof (body as { code?: unknown }).code === 'string' || 'detail' in body)
  )
}

// Every non-2xx answer reaches a caller with an error body. openapi-fetch
// 0.17 gives ``error = ''`` for an empty body and ``error: undefined`` with
// ``Content-Length: 0``, both falsy, so every ``if (error)`` in the SPA took
// a bare 502 from a proxy for a success (second verification of task
// 774fed68 found it on the task moves; a git grep counted 170 such checks).
// Correcting it here, where every typed call goes through, makes each of
// them right instead of rewriting each to test the status. The answer is
// replaced by one carrying the server's envelope with UNWORDED_CODE, with
// the original status and headers (minus the two that described the old
// body); a 2xx, and a refusal the server did word, pass untouched. Not
// covered: ``authFetch``, which hands the raw Response to its callers.
const envelopeMiddleware: Middleware = {
  async onResponse({ response }) {
    if (response.ok) return response
    const text = await response.clone().text()
    let body: unknown
    try {
      body = JSON.parse(text)
    } catch {
      body = undefined
    }
    if (isEnvelope(body)) return response
    const headers = new Headers(response.headers)
    headers.delete('Content-Length')
    headers.set('Content-Type', 'application/json')
    const status = String(response.status)
    const envelope = {
      code: UNWORDED_CODE,
      detail: i18n.t('error.unworded', { status }),
      params: { status },
      correlation_id: response.headers.get('X-Correlation-Id') ?? undefined,
    }
    return new Response(JSON.stringify(envelope), {
      status: response.status,
      statusText: response.statusText,
      headers,
    })
  },
}

export const api = createClient<paths>({ baseUrl: '/api' })
// openapi-fetch runs ``onResponse`` from the last registered to the first,
// so the envelope is registered first to see the answer the auth
// middleware settles on, a refreshed retry included.
api.use(envelopeMiddleware)
api.use(authMiddleware)

/** Tenant scoping header required by workspace-scoped operations. */
export function workspaceHeader(): { 'x-workspace-id': string } {
  const s = getSession()
  if (!s) throw new Error('no session')
  return { 'x-workspace-id': s.workspaceId }
}

/** Raw authenticated fetch for binary endpoints (multipart upload,
 * file download) where the typed JSON client does not fit. Mirrors
 * authMiddleware exactly: same bearer, tenant, elevation and locale
 * headers, and the same 401 → clearSession behaviour, so it never
 * escalates and stays consistent with the typed client. Do NOT set
 * Content-Type for FormData bodies — the browser adds the multipart
 * boundary. `path` is relative to the `/api` base. */
export async function authFetch(
  path: string,
  init: RequestInit = {},
): Promise<Response> {
  const s = getSession()
  if (!s) throw new Error('no session')
  const h = new Headers(init.headers)
  applyAuthHeaders(h, s.token)
  h.set('x-workspace-id', s.workspaceId)
  const res = await fetch(`/api${path}`, { ...init, headers: h })
  if (res.status !== 401 || !getSession()) return res
  // Same refresh-and-retry contract as the typed client.
  return sentAgain(s.token, res, (token) => {
    const headers = new Headers(init.headers)
    applyAuthHeaders(headers, token)
    headers.set('x-workspace-id', s.workspaceId)
    return fetch(`/api${path}`, { ...init, headers })
  })
}

/** The backend's error envelope is read in web/src/shared/errors.ts,
 * because how a failure becomes readable prose is a property of the
 * server's contract and the extension reads the same one. Re-exported
 * here so the SPA's ~60 call sites keep importing it from the client
 * they already import. */
export type { ApiError } from '../shared'
export { errCode, errParam } from '../shared'

/** The SPA's binding of the shared reader: it supplies the catalogue
 * sentence for the case where the server said nothing usable and there
 * is not even a code to show. Always a string -- a non-string ``detail``
 * (FastAPI's 422 sends an ARRAY) must never reach JSX. */
export function errMessage(e: unknown): string {
  return sharedErrMessage(e, i18n.t('error.generic'))
}

/** Unified server-side search (tasks + memory blobs). Returns the
 * subset of TASK ids that match the query, hits for ``kind='task'``
 * only (the SPA composes them with its structured client-side filters,
 * see TasksRoute). The endpoint itself is wider and returns
 * both kinds + snippets; this helper is the narrow consumer that
 * TasksRoute needs. Lives here (not in api/search.ts) until the schema
 * is regenerated -- the typed client doesn't expose /search yet.
 *
 * Aborts on the next call automatically via the caller's
 * AbortController (passed in init.signal); a debounce + abort pattern in
 * the route keeps fast typing from racing the network. */
export type ServerSearchHit = {
  kind: string
  task_id: string | null
  note_id: string | null
  part_id: string | null
  blob_id: string
  title: string | null
  snippet: string | null
  score: number
  // Set when a comment of the task (or an annotation of the note) won the
  // row; the snippet is then that comment's (docs/adr/0120).
  comment_id?: string | null
}

/** Fire-and-forget search-click telemetry (ADR-0035 recall_at_k). The
 * payload and what each field means live in web/src/shared/telemetry.ts,
 * because the extension emits the same event; this is the SPA's
 * transport for it. Errors are swallowed: telemetry must never break --
 * or even delay -- a navigation. */
export function logSearchClick(ev: SearchClickEvent): void {
  void authFetch(SEARCH_CLICK_PATH, {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify(searchClickBody(ev)),
  }).catch(() => {
    /* telemetry only */
  })
}

/** Rows per /search page; a page this long means the ranking may go on. */
export const SEARCH_PAGE = 100

export async function searchTasksByText(
  query: string,
  signal?: AbortSignal,
  kinds: string[] = ['task'],
  offset = 0,
): Promise<ServerSearchHit[]> {
  const res = await authFetch('/search', {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify({
      q: query,
      kinds,
      limit: SEARCH_PAGE,
      offset,
    }),
    signal,
  })
  if (!res.ok) {
    // 422 (empty q) and 401 propagate; the caller treats anything
    // non-2xx as "fall back to client-side filter only".
    return []
  }
  const data = (await res.json()) as ServerSearchHit[]
  return data
}

/** Server-side note search over the WHOLE corpus (not just the newest
 * window the plain list returns): ``GET /notes?q=`` filters by note
 * title, part body and tag name. ``tagId`` ANDs the active tag filter
 * so search composes with it. Typed via the shared client (auth +
 * X-Workspace-Id + 401-refresh handled by the middleware); ``data ?? []``
 * so a non-2xx (or a request superseded mid-type) degrades to the
 * caller's client-side filter over the already-loaded notes. */
export async function searchNotesByText(
  query: string,
  tagId?: string,
  signal?: AbortSignal,
  anyTagIds?: string[],
  kinds?: components['schemas']['NoteKind'][],
): Promise<components['schemas']['NoteListOut'][]> {
  const { data } = await api.GET('/notes', {
    params: {
      header: workspaceHeader(),
      query: {
        q: query,
        limit: 200,
        ...(tagId ? { tag_id: tagId } : {}),
        ...(anyTagIds && anyTagIds.length ? { any_tag_ids: anyTagIds } : {}),
        ...(kinds && kinds.length ? { kinds } : {}),
      },
    },
    signal,
  })
  return data?.items ?? []
}

// After auth we hold a token but no workspace context yet: fetch the
// user's workspaces and activate the remembered one (else the first).
// Switching later is in-app, no re-auth (ADR-0024). ``refreshToken``
// is the long-lived rotating credential returned by
// login/signup/verify-email/refresh; if absent the SPA falls back to
// the legacy "401 → /login" behaviour.
export async function establishSession(
  token: string,
  refreshToken?: string,
): Promise<void> {
  const { data, error } = await api.GET('/workspaces', {
    headers: { Authorization: `Bearer ${token}` },
  })
  if (error || !data || data.length === 0) {
    throw new Error(errMessage(error))
  }
  // Never land in an archived workspace: the list is name-ordered and
  // includes archived rows, so the old ``data[0]`` fallback dropped a
  // fresh browser straight into one whenever it sorted first.
  const pick = initialWorkspaceId(data, lastWorkspaceId())
  if (!pick) throw new Error(errMessage(error))
  setSession({ token, workspaceId: pick, refreshToken })
}
