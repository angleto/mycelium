import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { clearSession, getSession, setSession, switchWorkspace } from '../auth/session'
import { api, authFetch } from './client'

// What the client does with a 401. One about the access token is answered with
// a fresh token and the same request again, body included; one about what the
// request says leaves the session alone and is never sent twice.
//
// Observed on 2026-12-19 against 2.6 at 41cd7ce8: the replay threw a
// TypeError (a Request's stream cannot be sent again), and a wrong password
// rotated the refresh token of the session already open. On 30c94085 a wrong
// code to turn the second factor off was sent twice, two attempts for one.

const fetchMock = vi.hoisted(() => {
  const fn = vi.fn<typeof globalThis.fetch>()
  globalThis.fetch = fn
  return fn
})

const json = (status: number, body: unknown) =>
  new Response(JSON.stringify(body), {
    status,
    headers: { 'content-type': 'application/json' },
  })

const pathOf = (input: RequestInfo | URL) =>
  new URL(input instanceof Request ? input.url : String(input), 'http://localhost').pathname

let seen: { path: string; bearer: string | null; body: string }[] = []
/** What the server says of the token before the renewal. */
let refusal: () => Response

const renewals = () =>
  seen.filter((s) => s.path === '/api/auth/refresh').map((s) => JSON.parse(s.body).refresh_token)

beforeEach(() => {
  seen = []
  refusal = () => json(401, { code: 'auth.token_invalid' })
  setSession({ token: 'old', workspaceId: 'ws-1', refreshToken: 'r1' })
  fetchMock.mockImplementation(async (input, init) => {
    // As the browser does: building the request consumes or refuses a body.
    const req = new Request(
      input instanceof Request ? input : new URL(String(input), 'http://localhost'),
      init,
    )
    const path = pathOf(input)
    const bearer = req.headers.get('authorization')
    seen.push({ path, bearer, body: await req.text() })
    if (path === '/api/auth/refresh') return json(200, { token: 'new', refresh_token: 'r2' })
    if (path === '/api/auth/login') return json(401, { code: 'auth.invalid_credentials' })
    return bearer === 'Bearer new' ? json(200, { id: 't' }) : refusal()
  })
})

afterEach(() => {
  fetchMock.mockReset()
  clearSession()
})

describe('a 401', () => {
  it('of a write with an expired token is refreshed and replayed with its body', async () => {
    const { response } = await api.POST('/tasks', {
      params: { header: { 'x-workspace-id': 'ws-1' } },
      body: { title: 'kept' } as never,
    })
    expect(response.status).toBe(200)
    const writes = seen.filter((s) => s.path === '/api/tasks')
    expect(writes.map((w) => w.bearer)).toEqual(['Bearer old', 'Bearer new'])
    expect(writes.map((w) => JSON.parse(w.body))).toEqual([{ title: 'kept' }, { title: 'kept' }])
  })

  it.each(['auth.token_invalid', 'auth.token_revoked', 'auth.token_no_sub'])(
    'that says %s is about the token: renewed, and sent again',
    async (code) => {
      refusal = () => json(401, { code })
      expect((await api.GET('/workspaces')).response.status).toBe(200)
      expect((await authFetch('/notes', { method: 'POST', body: 'kept' })).status).toBe(200)
      expect(renewals()).toEqual(['r1'])
    },
  )

  it('of an upload with an expired token is refreshed and replayed with its file', async () => {
    const body = new FormData()
    body.set('file', new Blob(['bytes']), 'a.txt')
    expect((await authFetch('/tasks/t/attachments', { method: 'POST', body })).status).toBe(200)
    const uploads = seen.filter((s) => s.path === '/api/tasks/t/attachments')
    expect(uploads.map((u) => u.bearer)).toEqual(['Bearer old', 'Bearer new'])
    const sent = fetchMock.mock.calls.map(([, init]) => init?.body).filter((b) => b === body)
    expect(sent).toHaveLength(2)
  })

  it.each([
    'auth.invalid_totp',
    'auth.missing_bearer',
    'auth.workspace_required',
    'a.code_of_a_later_server',
  ])('that says %s is not: one request, and the session as it was', async (code) => {
    refusal = () => json(401, { code })
    const wrong = await api.POST('/mfa/disable', { body: { code: '000000' } })
    expect(wrong.response.status).toBe(401)
    expect((await api.POST('/mfa/activate', { body: { totp_code: '000000' } })).response.status).toBe(401)
    expect((await authFetch('/notes', { method: 'POST', body: 'x' })).status).toBe(401)
    expect(seen.map((s) => s.path)).toEqual(['/api/mfa/disable', '/api/mfa/activate', '/api/notes'])
    expect(getSession()).toEqual({ token: 'old', workspaceId: 'ws-1', refreshToken: 'r1' })
  })

  it('of a login leaves the open session as it is', async () => {
    const { response } = await api.POST('/auth/login', { body: { email: 'a@b.c', password: 'no' } })
    expect(response.status).toBe(401)
    expect(seen.map((s) => s.path)).toEqual(['/api/auth/login'])
    expect(getSession()?.token).toBe('old')
  })
})

// Every 401 of the server has a code. One without was written on the way: by a
// proxy that asks for a password of its own, or that keeps the status of a
// refusal and drops its words.
describe('a 401 with no code', () => {
  const tokenUntil = (seconds: number) =>
    `h.${btoa(JSON.stringify({ exp: Date.now() / 1000 + seconds }))}.s`
  const holding = (token: string) =>
    setSession({ token, workspaceId: 'ws-1', refreshToken: 'r1' })

  it.each([
    ['empty', () => new Response(null, { status: 401 })],
    ['a page', () => new Response('<html>401</html>', { status: 401 })],
    ['without a code', () => json(401, { detail: 'Unauthorized' })],
  ])('(%s) leaves a session whose token is still good as it is', async (_, answer) => {
    refusal = answer
    holding(tokenUntil(60))
    expect((await api.GET('/workspaces')).response.status).toBe(401)
    expect((await api.POST('/mfa/disable', { body: { code: '1' } })).response.status).toBe(401)
    expect(seen.map((s) => s.path)).toEqual(['/api/workspaces', '/api/mfa/disable'])
    expect(getSession()?.refreshToken).toBe('r1')
  })

  it('is answered with a renewal when the token has expired by its own date', async () => {
    refusal = () => new Response(null, { status: 401 })
    holding(tokenUntil(-1))
    expect((await api.GET('/workspaces')).response.status).toBe(200)
    expect(renewals()).toEqual(['r1'])
  })
})

// The tabs of a browser share one session, in localStorage, and each holds a
// copy. On 9d0e5dbe a tab renewed with its own copy: once another tab had
// renewed, that was a spent token, which the server takes for a stolen one.
describe('a session another tab has renewed', () => {
  const STORED = 'mycelium.session'
  const anotherTabRenewed = (token: string, refreshToken: string) =>
    localStorage.setItem(STORED, JSON.stringify({ token, workspaceId: 'ws-2', refreshToken }))
  it('is taken as it is, without renewing it again', async () => {
    anotherTabRenewed('new', 'r2')
    const { response } = await api.GET('/workspaces')
    expect(response.status).toBe(200)
    expect(renewals()).toEqual([])
    expect(getSession()).toEqual({ token: 'new', workspaceId: 'ws-1', refreshToken: 'r2' })
  })

  it('is renewed from where that tab left it when it has expired since', async () => {
    anotherTabRenewed('expired since', 'r1b')
    const { response } = await api.GET('/workspaces')
    expect(response.status).toBe(200)
    expect(renewals()).toEqual(['r1b'])
  })

  it('does not send a wrong code a third time', async () => {
    anotherTabRenewed('from the other tab', 'r2')
    const answers = [
      json(401, { code: 'auth.token_invalid' }),
      json(401, { code: 'auth.invalid_totp' }),
    ]
    refusal = () => answers.shift()!
    const { error } = await api.POST('/mfa/disable', { body: { code: '000000' } })
    expect(error).toMatchObject({ code: 'auth.invalid_totp' })
    expect(seen.map((s) => s.bearer)).toEqual(['Bearer old', 'Bearer from the other tab'])
  })

  it('is not put back to the spent tokens by choosing a workspace here', () => {
    anotherTabRenewed('new', 'r2')
    switchWorkspace('ws-3')
    expect(JSON.parse(localStorage.getItem(STORED)!)).toEqual({
      token: 'new',
      workspaceId: 'ws-3',
      refreshToken: 'r2',
    })
  })
})

describe('a renewal', () => {
  const refuseRenewalWith = (status: number, body: unknown) => {
    const answer = fetchMock.getMockImplementation()!
    fetchMock.mockImplementation(async (input, init) =>
      pathOf(input) === '/api/auth/refresh' ? json(status, body) : answer(input, init),
    )
  }

  it('is asked once for the requests refused together', async () => {
    const answers = await Promise.all([1, 2, 3].map(() => api.GET('/workspaces')))
    expect(answers.map((a) => a.response.status)).toEqual([200, 200, 200])
    expect(seen.filter((s) => s.path === '/api/auth/refresh')).toHaveLength(1)
  })

  it.each([
    [401, 'auth.token_invalid'],
    [403, 'auth.email_not_verified'],
  ])('refused by the server (%i %s) ends the session', async (status, code) => {
    refuseRenewalWith(status, { code })
    expect((await api.GET('/workspaces')).response.status).toBe(401)
    expect(getSession()).toBeNull()
  })

  // The first two signed the person out on 9d0e5dbe, with a refresh token still
  // good, and the others, which are a proxy's, on 30c94085.
  it.each([
    [502, {}],
    [429, { code: 'auth.rate_limited' }],
    [401, {}],
    [403, { message: 'Forbidden' }],
  ])('answered %i %j leaves the session for the next request', async (status, body) => {
    refuseRenewalWith(status, body)
    expect((await api.GET('/workspaces')).response.status).toBe(401)
    expect(getSession()?.refreshToken).toBe('r1')
  })
})
