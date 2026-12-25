import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { StrictMode, act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { Outlet } from 'react-router-dom'
import App from '../App'
import { clearSession, getSession } from '../auth/session'
import { deviceTokenFor } from '../auth/deviceTokens'
import '../i18n'

// The confirmation link, opened in the real App: its providers and its routes
// are the subject, because what broke was a provider above the routes that
// remounted the page as the session opened. The server is a double that, like
// the real one, takes a token once.
//
// Observed on 2026-12-19 against 2.6 at 41cd7ce8, as in production that day:
// the first test found the token sent three times (the page, the page mounted
// again, the client's replay) and no home; the unreachable-server one stayed
// on "Verifying...".

vi.mock('../components/AppShell', () => ({ AppShell: () => <Outlet /> }))
vi.mock('./TodayRoute', () => ({ TodayRoute: () => <p id="home">home</p> }))

const fetchMock = vi.hoisted(() => {
  const fn = vi.fn<(...args: unknown[]) => Promise<Response>>()
  globalThis.fetch = fn as unknown as typeof globalThis.fetch
  return fn
})

const json = (status: number, body: unknown) =>
  new Response(JSON.stringify(body), {
    status,
    headers: { 'content-type': 'application/json' },
  })

const pathOf = (input: unknown) =>
  new URL(input instanceof Request ? input.url : String(input), 'http://localhost').pathname

const calls = (path: string) => fetchMock.mock.calls.filter(([r]) => pathOf(r) === path).length

let root: Root | null = null
let host: HTMLDivElement | null = null

async function open(strict = false, link = '/verify-email#token=once'): Promise<HTMLDivElement> {
  window.history.replaceState(null, '', link)
  const el = document.createElement('div')
  host = el
  document.body.appendChild(el)
  await act(async () => {
    root = createRoot(el)
    root.render(strict ? <StrictMode><App /></StrictMode> : <App />)
    await new Promise((r) => setTimeout(r, 50))
  })
  return el
}

beforeEach(() => {
  localStorage.clear()
  clearSession()
})

afterEach(() => {
  act(() => root?.unmount())
  root = null
  host?.remove()
  host = null
  fetchMock.mockReset()
  clearSession()
})

describe('VerifyEmailRoute', () => {
  it('sends the token once, opens the session and lands on the home', async () => {
    let taken = false
    fetchMock.mockImplementation(async (input) => {
      switch (pathOf(input)) {
        case '/api/auth/verify-email':
          if (taken) return json(401, { code: 'auth.verification_token_invalid', detail: 'used' })
          taken = true
          return json(200, { token: 'access', refresh_token: 'refresh' })
        case '/api/workspaces':
          return json(200, [{ id: 'ws-1', name: 'Personal', status: 'active' }])
        case '/api/auth/refresh':
          return json(200, { token: 'access-2', refresh_token: 'refresh-2' })
        default:
          return json(200, [])
      }
    })
    const el = await open()
    expect(calls('/api/auth/verify-email')).toBe(1)
    expect(el.querySelector('#home')).not.toBeNull()
    expect(getSession()?.token).toBe('access')
  })

  it('sends it once where effects run twice, as in development', async () => {
    fetchMock.mockImplementation(async (input) =>
      pathOf(input) === '/api/workspaces'
        ? json(200, [{ id: 'ws-1', name: 'Personal', status: 'active' }])
        : json(200, { token: 'access', refresh_token: 'refresh' }),
    )
    const el = await open(true)
    expect(calls('/api/auth/verify-email')).toBe(1)
    expect(el.querySelector('#home')).not.toBeNull()
  })

  // On 8fa24afb the answer carried no device token and nothing was kept.
  it('keeps the device token under the address of the account', async () => {
    fetchMock.mockImplementation(async (input) => {
      switch (pathOf(input)) {
        case '/api/auth/verify-email':
          return json(200, { token: 'access', refresh_token: 'refresh', device_token: 'dt1.mine' })
        case '/api/auth/me':
          return json(200, { user_id: 'u', email: 'owner@example.test' })
        case '/api/workspaces':
          return json(200, [{ id: 'ws-1', name: 'Personal', status: 'active' }])
        default:
          return json(200, [])
      }
    })
    await open()
    expect(deviceTokenFor('Owner@example.test')).toBe('dt1.mine')
  })

  it('says a refused link is invalid', async () => {
    fetchMock.mockImplementation(async () =>
      json(401, { code: 'auth.verification_token_invalid', detail: 'no' }),
    )
    const el = await open()
    expect(el.querySelector('.err')?.textContent).toContain('invalid or expired')
  })

  // The page used to take the token from the query, which is written in the
  // access logs on the way: a link sent then is refused, unsent and unread.
  it('does not take a token from the query', async () => {
    const el = await open(false, '/verify-email?token=once')
    expect(calls('/api/auth/verify-email')).toBe(0)
    expect(el.querySelector('.err')?.textContent).toContain('invalid or expired')
  })

  it('takes a second link opened in the same tab', async () => {
    const sent: string[] = []
    fetchMock.mockImplementation(async (input) => {
      if (pathOf(input) !== '/api/auth/verify-email') return json(200, [])
      sent.push(((await (input as Request).json()) as { token: string }).token)
      return json(401, { code: 'auth.verification_token_invalid', detail: 'no' })
    })
    await open()
    await act(async () => {
      window.location.hash = '#token=twice'
      await new Promise((r) => setTimeout(r, 50))
    })
    expect(sent).toEqual(['once', 'twice'])
  })

  it('does not wait for ever on a server it cannot reach', async () => {
    fetchMock.mockRejectedValue(new TypeError('Failed to fetch'))
    const el = await open()
    expect(el.querySelector('.err')).not.toBeNull()
  })
})
