// The only place in this extension that reaches the network.
//
// Everything else asks the worker, and the worker asks the server. That
// is what makes the on/off switch a guarantee rather than a hope: there
// is one function to gate, and gating it provably stops every outbound
// request. It is also why no CORS grant is needed on the server -- the
// worker's host permission covers its fetches, so the deployment's
// allowlist, which also fronts the machine-to-machine surfaces, does not
// have to learn about a browser-controlled origin.
//
// Four things happen here and nowhere else:
//
//   a deadline          fetch has none of its own and will wait as long
//                       as the network will, holding a promise, a loading
//                       state and whatever the panel mounted around it;
//   a correlation id    minted per request and sent, so one user action
//                       that fans out is one thread through the server's
//                       log, and a timeout -- which has no response to
//                       read -- still resolves in the access log if the
//                       request arrived;
//   failure mapping     one status-to-code translation, so a caller
//                       branches on a stable code and never on prose;
//   the 401 answer      an agent token has no refresh, so there is
//                       nothing to retry and the credential is dropped;
//   the worker          every write names the working session it belongs
//                       to (below), opened here and reopened here.

import { errCode, errMessage } from '@shared'
import { config } from './config'
import { clearCaches, storage, type StoredConnection } from './storage'
import type { Failure, FailureCode, Result } from '../shared/protocol'

/** Read deadline. Comfortably above the server's own 2s semantic-search
 *  budget, so a query that degrades to text matches still ARRIVES: a
 *  deadline near that number turns the same query into a coin flip
 *  between "no results" and "lexical results". */
const READ_DEADLINE_MS = 8_000
/** Writes and uploads. Longer, because an attachment is bytes and the
 *  wrong answer here is telling someone their save failed when it
 *  landed. */
const WRITE_DEADLINE_MS = 20_000

export interface CallOptions {
  method?: string
  /** A read sent as POST because its question is a body (POST /search).
   *  The method does not say it, the caller does: it names no worker,
   *  waits the read deadline and may be repeated after a timeout, as a
   *  GET does. */
  read?: boolean
  body?: unknown
  /** Multipart, for an attachment. Sent instead of `body`. */
  form?: FormData
  query?: Record<string, string | string[] | undefined>
  /** Coalesces consecutive autosaves into one revision. Omitting it on an
   *  edit surface fragments the history into one revision per keystroke
   *  batch. */
  editSessionId?: string
  /** Narrows note retrieval to one project; the server scopes note hits
   *  by it and cannot express a client-wide note scope in one call. */
  projectId?: string
  /** Claimed by the server in the same transaction as the mutation, so a
   *  retry replays the first answer instead of creating a second thing.
   *  Its presence is what makes a timed-out create safe to repeat. */
  idempotencyKey?: string
  signal?: AbortSignal
  deadlineMs?: number
  /** Internal: the call that opens or closes the worker itself, which
   *  names none. */
  withoutWorker?: boolean
  /** Internal: this is the one repeat after the worker was found closed. */
  reopened?: boolean
}

/** The header a write names its working session in. */
export const WORKER_HEADER = 'X-Mycelium-Worker'

// The working session this browser writes as.
//
// The credential is an assistant's agent token, and the server asks a model
// with a credential of its own to name, on every write on a task, a worker
// it opened (task.write.needs_worker otherwise): one credential may stand
// behind several sessions, and only an id the server issued tells their
// writes apart. So this extension opens one, the way any other client does
// (POST /tasks/workers), and sends it on every write.
//
// One per browser session, per workspace, per credential. Not one per
// panel: the panel opens and closes all day while every request goes
// through this one background, and a panel being closed is not an event the
// browser reliably delivers, so a worker bound to it would be left open by
// every close anyway. Not one minted by the connect ceremony either: the
// credential is account-bound and reaches every workspace of its holder,
// while a worker belongs to one, and it lasts 90 days while the server
// closes a worker idle for 6 hours.
//
// Who closes it: Disconnect does, before the secret is forgotten. A browser
// that quits says nothing, and the server closes the worker once it has been
// idle (it holds no task, so nothing waits on it). A worker the server
// closed that way answers the next write with worker.not_found, refused
// before anything was written, so the write is repeated once under a newly
// opened worker.
const opening = new Map<string, Promise<Result<string>>>()

async function workerId(conn: StoredConnection): Promise<Result<string>> {
  const stored = await storage.worker(conn)
  if (stored) return { ok: true, data: stored }
  const key = `${conn.workspaceId}:${conn.assistantId}`
  let pending = opening.get(key)
  if (!pending) {
    // One open at a time: two writes in flight would otherwise open two
    // sessions for one browser.
    pending = (async (): Promise<Result<string>> => {
      const opened = await call<{ id: string }>(conn, '/tasks/workers', {
        method: 'POST',
        body: { label: 'browser extension' },
        withoutWorker: true,
      })
      if (!opened.ok) return opened
      await storage.setWorker(conn, opened.data.id)
      return { ok: true, data: opened.data.id }
    })().finally(() => opening.delete(key))
    opening.set(key, pending)
  }
  return pending
}

/** Close the worker this browser opened for ``conn``, if it opened one, and
 *  forget it. Asked before a credential is forgotten; a close that fails
 *  is left to the server, which closes an idle worker on its own. */
export async function closeWorker(conn: StoredConnection): Promise<void> {
  const id = await storage.worker(conn)
  if (!id) return
  await storage.forgetWorker(conn)
  if (!conn.secret || conn.revoked) return
  await call(conn, `/tasks/workers/${encodeURIComponent(id)}/close`, {
    method: 'POST',
    withoutWorker: true,
  })
}

function statusToCode(status: number): FailureCode {
  if (status === 401) return 'unauthenticated'
  if (status === 403) return 'forbidden'
  if (status === 404) return 'not_found'
  if (status === 409) return 'conflict'
  if (status === 429) return 'server'
  if (status >= 400 && status < 500) return 'invalid'
  return 'server'
}

/** A retry can succeed AND cannot duplicate anything. A read always
 *  qualifies. A version-guarded write does too, even after a timeout: if
 *  the first attempt landed, the version moved and the retry conflicts
 *  rather than writing twice. A create does not, which is why the panel
 *  offers "check" instead of "retry" there. */
function retryable(code: FailureCode, reads: boolean, idempotent: boolean): boolean {
  if (code === 'network' || code === 'server') return true
  // A read may always be repeated. A write may not, UNLESS it carried an
  // idempotency key: the server claimed it in the same transaction as
  // the mutation, so a second attempt replays the first answer rather
  // than creating a second thing. That is the difference between
  // offering "check" and offering "retry" after a timeout.
  if (code === 'timeout') return reads || idempotent
  return false
}

function url(path: string, query: CallOptions['query']): string {
  const target = new URL(config.apiUrl + path)
  for (const [key, value] of Object.entries(query ?? {})) {
    if (value === undefined) continue
    if (Array.isArray(value)) for (const v of value) target.searchParams.append(key, v)
    else target.searchParams.set(key, value)
  }
  return target.toString()
}

function language(): string {
  // The same value the panel renders in, so its own text and the
  // server's error sentence agree. Better than the app's fixed English:
  // there, a localized `detail` can arrive wrapped in English chrome.
  return chrome.i18n.getUILanguage().startsWith('it') ? 'it' : 'en'
}

/** Mints the request's correlation id. Hex, so it survives the server's
 *  own validation, which replaces anything unbounded or newline-bearing
 *  rather than writing it into a log line. */
function mintCorrelationId(): string {
  return crypto.randomUUID().replace(/-/g, '')
}

async function readBody(res: Response): Promise<unknown> {
  try {
    return await res.json()
  } catch {
    return null
  }
}

/** Never throws. Every caller has to render an outcome either way, and a
 *  throw would mean each one invents its own. */
export async function call<T>(
  conn: StoredConnection,
  path: string,
  options: CallOptions = {},
): Promise<Result<T>> {
  const method = options.method ?? 'GET'
  const reads = method === 'GET' || options.read === true
  const idempotent = options.idempotencyKey !== undefined
  const correlationId = mintCorrelationId()
  const deadline = options.deadlineMs ?? (reads ? READ_DEADLINE_MS : WRITE_DEADLINE_MS)

  const headers: Record<string, string> = {
    Accept: 'application/json',
    Authorization: `Bearer ${conn.secret}`,
    'X-Workspace-Id': conn.workspaceId,
    'X-Correlation-Id': correlationId,
    'Accept-Language': language(),
  }
  if (options.projectId) headers['X-Project-Id'] = options.projectId
  if (options.idempotencyKey) headers['Idempotency-Key'] = options.idempotencyKey
  if (options.editSessionId) headers['X-Edit-Session-Id'] = options.editSessionId
  if (options.body !== undefined) headers['Content-Type'] = 'application/json'
  // A read names no worker, as the CLI's do not: a worker the server closed
  // would otherwise break reads that need none, and a read sent as POST
  // would open a worker for a session that wrote nothing.
  let worker: string | undefined
  if (!reads && !options.withoutWorker) {
    const opened = await workerId(conn)
    if (!opened.ok) return opened
    worker = opened.data
    headers[WORKER_HEADER] = worker
  }
  // Never X-Admin-Mode, never X-Workspace-Role: this extension operates
  // at the credential's own authority and has no business asking for
  // elevation.

  const timer = new AbortController()
  const deadlineTimer = setTimeout(() => timer.abort(), deadline)
  // The caller's signal (a superseded keystroke) and ours (the deadline)
  // both have to be able to stop the request.
  const signal = options.signal
    ? AbortSignal.any([options.signal, timer.signal])
    : timer.signal

  let res: Response
  try {
    res = await fetch(url(path, options.query), {
      method,
      headers,
      body: options.form ?? (options.body === undefined ? undefined : JSON.stringify(options.body)),
      signal,
    })
  } catch {
    clearTimeout(deadlineTimer)
    // Which abort it was decides the code, not the exception: fetch
    // reports both the same way.
    // A caller that aborted on purpose is not a failure to report.
    if (options.signal?.aborted) {
      return { ok: false, error: { code: 'network', message: 'superseded', retryable: false } }
    }
    const timedOut = timer.signal.aborted
    const code: FailureCode = timedOut ? 'timeout' : 'network'
    return {
      ok: false,
      error: {
        code,
        message: timedOut ? 'deadline' : 'unreachable',
        retryable: retryable(code, reads, idempotent),
        // No response, so no server-side value: ours is all there is.
        correlationId,
      },
    }
  }
  clearTimeout(deadlineTimer)

  if (res.ok) {
    if (res.status === 204) return { ok: true, data: undefined as T }
    return { ok: true, data: (await readBody(res)) as T }
  }

  const body = await readBody(res)
  const code = statusToCode(res.status)

  if (worker !== undefined && errCode(body) === 'worker.not_found') {
    // Closed by the server since it was opened (idle), or not this
    // credential's. Refused before the write ran, so repeating it cannot
    // write twice; repeated once, so a refusal that persists is reported.
    await storage.forgetWorker(conn)
    if (!options.reopened) return call<T>(conn, path, { ...options, reopened: true })
  }

  if (code === 'unauthenticated') {
    // An agent token has no refresh, and the server collapses unknown,
    // revoked, expired and deactivated into one answer. There is nothing
    // to single-flight and no retry that can succeed, so the credential
    // is dropped now rather than replayed. Every row it stands behind,
    // and no more: one CREDENTIAL dying says nothing about another, but
    // an account-bound one stands behind a row per workspace and marking
    // only the one that happened to make the call would leave the panel
    // offering switches that all fail.
    await markRevoked(conn)
  }

  const params = (body as { params?: Record<string, unknown> } | null)?.params
  const currentVersion =
    typeof params?.current_version === 'number' ? params.current_version : undefined

  const failure: Failure = {
    code,
    // The server's own sentence, already localized by Accept-Language.
    // The catalogue key is only reached when it said nothing usable.
    message: errMessage(body, errCode(body) ?? `HTTP ${res.status}`),
    retryable: retryable(code, reads, idempotent),
    // The value the SERVER logged, which is the one worth quoting; ours
    // is the fallback for the case where there was no response at all.
    correlationId:
      (body as { correlation_id?: string } | null)?.correlation_id ??
      res.headers.get('X-Correlation-Id') ??
      correlationId,
  }
  if (currentVersion !== undefined) failure.currentVersion = currentVersion
  return { ok: false, error: failure }
}

async function markRevoked(dead: StoredConnection): Promise<void> {
  for (const row of await storage.connections()) {
    if (row.assistantId !== dead.assistantId) continue
    // The secret goes, the row stays: the panel has to be able to say
    // WHICH workspaces need reconnecting, by name, rather than showing
    // an empty list and letting the person work out what happened.
    await storage.putConnection({ ...row, secret: '', revoked: true })
    await storage.forgetWorker(row)
    await clearCaches(row.workspaceId)
  }
}

/** The two device-authorization calls, which carry no credential because
 *  the whole point is that there is not one yet.
 *
 *  Here rather than in linking.ts for the reason at the top of this file:
 *  there is exactly ONE place that reaches the network, and that is what
 *  makes the on/off switch a guarantee rather than a hope. A connect
 *  ceremony that fetched on its own would be a second place, and the one
 *  that is easiest to forget when auditing what the extension talks to.
 *
 *  No Authorization header, no workspace header, and no retry: the caller
 *  is a poll loop that will ask again on its own schedule, so a failure
 *  here is reported rather than repaired. */
export async function callUnauthenticated<T>(
  path: string,
  body: unknown,
): Promise<Result<T>> {
  const correlationId = mintCorrelationId()
  const timer = new AbortController()
  const deadlineTimer = setTimeout(() => timer.abort(), READ_DEADLINE_MS)
  let res: Response
  try {
    res = await fetch(config.apiUrl + path, {
      method: 'POST',
      headers: {
        Accept: 'application/json',
        'Content-Type': 'application/json',
        'X-Correlation-Id': correlationId,
        'Accept-Language': language(),
      },
      body: JSON.stringify(body),
      signal: timer.signal,
    })
  } catch {
    clearTimeout(deadlineTimer)
    const timedOut = timer.signal.aborted
    return {
      ok: false,
      error: {
        code: timedOut ? 'timeout' : 'network',
        message: timedOut ? 'deadline' : 'unreachable',
        // A poll loop asks again by itself; saying "retryable" here would
        // invite a second mechanism to do the same thing.
        retryable: false,
        correlationId,
      },
    }
  }
  clearTimeout(deadlineTimer)

  if (res.ok) return { ok: true, data: (await readBody(res)) as T }

  const payload = await readBody(res)
  const domain = errCode(payload)
  return {
    ok: false,
    error: {
      // The DOMAIN code decides, not the status: waiting, refused and
      // timed out all arrive as 400, and they mean keep asking, stop, and
      // start again. Reading the status alone would collapse three
      // different next actions into one.
      code: deviceFailure(domain) ?? statusToCode(res.status),
      message: errMessage(payload, domain ?? `HTTP ${res.status}`),
      retryable: false,
      correlationId:
        (payload as { correlation_id?: string } | null)?.correlation_id ?? correlationId,
    },
  }
}

/** The server's domain codes for this flow, mapped to what the caller
 *  does next. Anything else falls through to the status. */
function deviceFailure(domain: string | undefined): FailureCode | undefined {
  if (domain === 'auth.device_pending') return 'pending'
  if (domain === 'auth.device_denied') return 'denied'
  if (domain === 'auth.device_expired') return 'expired'
  if (domain === 'auth.device_code_invalid') return 'not_found'
  return undefined
}
