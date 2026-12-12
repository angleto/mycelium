import createClient, { type Middleware } from 'openapi-fetch'
import {
  clearSession,
  getSession,
  getWorkspaceRole,
  isAdminMode,
  lastWorkspaceId,
  setSession,
  updateSessionTokens,
} from '../auth/session'
import i18n from '../i18n'
import { initialWorkspaceId } from '../lib/workspaceChoice'
import { signWithPasskey } from '../lib/webauthn'
import {
  type ApiError,
  SEARCH_CLICK_PATH,
  type SearchClickEvent,
  type components,
  errMessage as sharedErrMessage,
  type paths,
  searchClickBody,
} from '../shared'

// Single-flight refresh promise: many in-flight requests may all
// 401 at once when the access JWT expires; without coalescing, each
// would race to /auth/refresh and the second arrival would replay a
// now-used refresh row (theft signal → family revoked → all logged
// out). Holding one promise per refresh attempt collapses the storm
// into one rotation and shares the result.
let inflightRefresh: Promise<string | null> | null = null

/** Rotate the access (+ refresh) token via /auth/refresh. Returns
 * the new access token (or null if refresh failed / no refresh token
 * is held, in which case the caller drops the session). The promise
 * is cached for the lifetime of the rotation so concurrent 401s
 * collapse to one server roundtrip. */
async function refreshAccessToken(): Promise<string | null> {
  if (inflightRefresh) return inflightRefresh
  const s = getSession()
  if (!s || !s.refreshToken) return null
  inflightRefresh = (async () => {
    try {
      const res = await fetch('/api/auth/refresh', {
        method: 'POST',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify({ refresh_token: s.refreshToken }),
      })
      if (!res.ok) return null
      const data = (await res.json()) as {
        token: string
        refresh_token: string
      }
      updateSessionTokens(data.token, data.refresh_token)
      return data.token
    } catch {
      return null
    } finally {
      inflightRefresh = null
    }
  })()
  return inflightRefresh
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
// Every request is copied, untouched, once its headers are set and before
// it is sent (``pristine``): a Request's body is a stream the first send
// consumes, so anything that sends the request again sends a fresh clone of
// that copy rather than the spent original. Keyed weakly by the request
// openapi-fetch hands to onRequest and again to onResponse, so the copy
// lives exactly as long as the request does.
//
// On 401 the middleware tries one refresh and sends the request again
// transparently; only if refresh fails do we drop the session and let
// RequireAuth route to /login. The refresh path itself is /auth/refresh
// (NoAuthMiddleware) so it can't loop.
//
// On 403 ``step_up.required`` the act is reserved to the person and waits
// for their passkey (docs/adr/0112): see ``stepUpThenResend``.
const pristine = new WeakMap<Request, Request>()

/** A fresh, unsent copy of ``original`` with the current bearer: the same
 *  method, URL, body and authority headers it was first sent with. */
function resendable(original: Request, token: string): Request {
  const copy = original.clone()
  copy.headers.set('Authorization', `Bearer ${token}`)
  return copy
}

const authMiddleware: Middleware = {
  onRequest({ request }) {
    const s = getSession()
    if (s) request.headers.set('Authorization', `Bearer ${s.token}`)
    if (s && isAdminMode()) request.headers.set('X-Admin-Mode', '1')
    const wr = s ? getWorkspaceRole() : ''
    if (wr) request.headers.set('X-Workspace-Role', wr)
    request.headers.set('Accept-Language', i18n.language)
    pristine.set(request, request.clone())
    return request
  },
  async onResponse({ request, response }) {
    const original = pristine.get(request)
    let res = response
    if (res.status === 401 && getSession()) {
      // Avoid recursion: a 401 on /auth/refresh itself means the
      // refresh token is dead — drop session immediately.
      if (new URL(request.url).pathname.endsWith('/auth/refresh')) {
        clearSession()
        return res
      }
      const fresh = await refreshAccessToken()
      if (!fresh) {
        clearSession()
        return res
      }
      if (!original) return res
      res = await fetch(resendable(original, fresh))
    }
    // The approval itself is never held for approval: it is not a reserved
    // act, and answering one with another prompt would be a loop.
    if (!original || new URL(request.url).pathname.includes('/step-up/')) return res
    return stepUpThenResend(res, (stepUpId) => {
      const again = resendable(original, getSession()?.token ?? '')
      again.headers.set(STEP_UP_HEADER, stepUpId)
      return fetch(again)
    })
  },
}

export const api = createClient<paths>({ baseUrl: '/api' })
api.use(authMiddleware)

/** The header a request names its approved step-up in. */
export const STEP_UP_HEADER = 'X-Mycelium-Step-Up'

// One passkey ceremony at a time: a browser runs one
// navigator.credentials.get and aborts the one in flight when another
// starts, so two reserved writes refused together are approved one after
// the other rather than cancelling each other.
let ceremony: Promise<unknown> = Promise.resolve()

function oneAtATime<T>(run: () => Promise<T>): Promise<T> {
  const next = ceremony.then(run, run)
  ceremony = next.catch(() => undefined)
  return next
}

/** A person's reserved write the server held for their passkey: sign the
 *  act with the passkey in this browser, approve it, and send the request
 *  again, once, naming the approval (``resend``). The server runs it only
 *  if what arrives is the act it held, byte for byte.
 *
 *  Anything else comes back as it was, for the caller to show: a response
 *  that is not ``step_up.required``, a refusal without options (no passkey
 *  of the person's: the 403 says to register one), a browser without
 *  passkeys or a prompt the person cancelled (the signature throws). A
 *  refused approval comes back as the approval's own error, which says
 *  why. The resend is never
 *  inspected here again, so this asks at most once per request. */
export async function stepUpThenResend(
  response: Response,
  resend: (stepUpId: string) => Promise<Response>,
): Promise<Response> {
  if (response.status !== 403) return response
  let refusal: ApiError | null
  try {
    refusal = (await response.clone().json()) as ApiError
  } catch {
    return response
  }
  if (refusal?.code !== 'step_up.required') return response
  const params = (refusal.params ?? {}) as { step_up_id?: unknown; options?: unknown }
  const stepUpId = typeof params.step_up_id === 'string' ? params.step_up_id : ''
  const options =
    params.options && typeof params.options === 'object'
      ? (params.options as Record<string, unknown>)
      : null
  if (!stepUpId || !options) return response
  let assertion: Record<string, unknown>
  try {
    assertion = await oneAtATime(() => signWithPasskey(options))
  } catch {
    return response
  }
  const approved = await api.POST('/step-up/{step_up_id}/approve', {
    params: { path: { step_up_id: stepUpId } },
    body: { assertion },
  })
  if (approved.error !== undefined) {
    return new Response(JSON.stringify(approved.error), {
      status: approved.response.status,
      headers: { 'content-type': 'application/json' },
    })
  }
  return resend(stepUpId)
}

/** Tenant scoping header required by workspace-scoped operations. */
export function workspaceHeader(): { 'x-workspace-id': string } {
  const s = getSession()
  if (!s) throw new Error('no session')
  return { 'x-workspace-id': s.workspaceId }
}

/** Raw authenticated fetch for binary endpoints (multipart upload,
 * file download) where the typed JSON client does not fit. Mirrors
 * authMiddleware exactly: same bearer, tenant, elevation and locale
 * headers, the same 401 refresh-and-retry, and the same passkey step-up,
 * so it never escalates and stays consistent with the typed client. Do NOT
 * set Content-Type for FormData bodies — the browser adds the multipart
 * boundary. `path` is relative to the `/api` base.
 *
 * Sending again reuses ``init``: a string, Blob, FormData, URLSearchParams
 * or buffer body is sent again as it was (a form with a new boundary is
 * the same act to the server, which reads forms field by field). A stream
 * body cannot be read twice, so a request carrying one is never resent:
 * its 401 or 403 comes back as it is. */
export async function authFetch(
  path: string,
  init: RequestInit = {},
): Promise<Response> {
  const s = getSession()
  if (!s) throw new Error('no session')
  // The authority the request is first sent with is the one every resend
  // carries: only the bearer may change in between.
  const headers = new Headers(init.headers)
  applyAuthHeaders(headers, s.token)
  headers.set('x-workspace-id', s.workspaceId)
  const send = (token: string, stepUpId?: string) => {
    const h = new Headers(headers)
    h.set('Authorization', `Bearer ${token}`)
    if (stepUpId) h.set(STEP_UP_HEADER, stepUpId)
    return fetch(`/api${path}`, { ...init, headers: h })
  }
  const replayable = !(init.body instanceof ReadableStream)
  let res = await send(s.token)
  if (res.status === 401 && getSession()) {
    // Same refresh-and-retry contract as the typed client.
    const fresh = await refreshAccessToken()
    if (!fresh) {
      clearSession()
      return res
    }
    if (!replayable) return res
    res = await send(fresh)
  }
  if (!replayable) return res
  return stepUpThenResend(res, (stepUpId) =>
    send(getSession()?.token ?? s.token, stepUpId),
  )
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
 * only (the SPA composes them with its structured client-side filters
 * via id-set intersection). The endpoint itself is wider and returns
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

export async function searchTasksByText(
  query: string,
  signal?: AbortSignal,
  kinds: string[] = ['task'],
): Promise<ServerSearchHit[]> {
  const res = await authFetch('/search', {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify({
      q: query,
      kinds,
      limit: 100,
      operation_id: 'tasks-route-search',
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
