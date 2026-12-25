import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { clearSession, getSession, setSession, switchWorkspace } from '../auth/session'
import { api } from './client'

// What the client does with a 401. A request whose access token expired is
// sent again with a fresh one, body included; a 401 of a route that takes
// credentials is about those credentials and leaves the session alone.
//
// Observed on 2026-12-19 against 2.6 at 41cd7ce8: the replay threw a
// TypeError (a Request's stream cannot be sent again), and a wrong password
// rotated the refresh token of the session already open.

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

beforeEach(() => {
  seen = []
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
    return bearer === 'Bearer new' ? json(200, { id: 't' }) : json(401, { code: 'auth.invalid_token' })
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

  it('of a read with an expired token is refreshed and replayed', async () => {
    const { response } = await api.GET('/workspaces')
    expect(response.status).toBe(200)
  })

  it('of a login leaves the open session as it is', async () => {
    const { response } = await api.POST('/auth/login', { body: { email: 'a@b.c', password: 'no' } })
    expect(response.status).toBe(401)
    expect(seen.map((s) => s.path)).toEqual(['/api/auth/login'])
    expect(getSession()?.token).toBe('old')
  })
})

// The tabs of a browser share one session, in localStorage, and each holds a
// copy. On 9d0e5dbe a tab renewed with its own copy: once another tab had
// renewed, that was a spent token, which the server takes for a stolen one.
describe('a session another tab has renewed', () => {
  const STORED = 'mycelium.session'
  const anotherTabRenewed = (token: string, refreshToken: string) =>
    localStorage.setItem(STORED, JSON.stringify({ token, workspaceId: 'ws-2', refreshToken }))
  const renewals = () =>
    seen.filter((s) => s.path === '/api/auth/refresh').map((s) => JSON.parse(s.body).refresh_token)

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
  const refuseRenewalWith = (status: number) => {
    const answer = fetchMock.getMockImplementation()!
    fetchMock.mockImplementation(async (input, init) =>
      pathOf(input) === '/api/auth/refresh' ? json(status, {}) : answer(input, init),
    )
  }

  it('is asked once for the requests refused together', async () => {
    const answers = await Promise.all([1, 2, 3].map(() => api.GET('/workspaces')))
    expect(answers.map((a) => a.response.status)).toEqual([200, 200, 200])
    expect(seen.filter((s) => s.path === '/api/auth/refresh')).toHaveLength(1)
  })

  it('refused by the server ends the session', async () => {
    refuseRenewalWith(401)
    expect((await api.GET('/workspaces')).response.status).toBe(401)
    expect(getSession()).toBeNull()
  })

  // Both signed the person out on 9d0e5dbe, with a refresh token still good.
  it.each([502, 429])('answered %i leaves the session for the next request', async (status) => {
    refuseRenewalWith(status)
    expect((await api.GET('/workspaces')).response.status).toBe(401)
    expect(getSession()?.refreshToken).toBe('r1')
  })
})
