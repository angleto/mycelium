import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { MemoryRouter } from 'react-router-dom'
import i18n from 'i18next'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { SettingsAccountRoute } from './SettingsAccountRoute'
import { rememberDeviceToken } from '../auth/deviceTokens'
import { clearSession, setSession } from '../auth/session'
import '../i18n'

// Turning the second factor off counts wrong codes as failed sign-ins
// (docs/adr/0128, point 7): the page presents this browser as the login does,
// and shows the wait as the server words it. On 0761f71f the body held the
// code alone.

const fetchMock = vi.hoisted(() => {
  const fn = vi.fn<(...args: unknown[]) => Promise<Response>>()
  globalThis.fetch = fn as unknown as typeof globalThis.fetch
  return fn
})

const DELAYED = 'Too many failed attempts for this address; try again in 30 seconds'

let root: Root | null = null
let host: HTMLDivElement | null = null
let sent: unknown[] = []
let answer: () => Response

function json(status: number, body: unknown): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'content-type': 'application/json' },
  })
}

beforeEach(async () => {
  localStorage.clear()
  await i18n.changeLanguage('en')
  sent = []
  setSession({ token: 'access', refreshToken: 'r1', workspaceId: 'ws-1' })
  fetchMock.mockImplementation(async (input) => {
    const request = input instanceof Request ? input : new Request(input as string)
    switch (new URL(request.url, 'http://localhost').pathname) {
      case '/api/auth/me':
        return json(200, { user_id: 'u', email: 'Owner@example.test' })
      case '/api/mfa/status':
        return json(200, { enabled: true, pending: false, backup_codes_remaining: 10 })
      case '/api/mfa/disable':
        sent.push(await request.json())
        return answer()
      case '/api/auth/refresh':
        return json(200, { token: 'access-2', refresh_token: 'r2' })
      default:
        return json(404, { code: 'x', detail: 'unstubbed' })
    }
  })
})

afterEach(() => {
  act(() => root?.unmount())
  root = null
  host?.remove()
  host = null
  fetchMock.mockReset()
  clearSession()
  localStorage.clear()
})

/** Opens the page and sends the code that turns the second factor off. */
async function disableWith(code: string): Promise<HTMLDivElement> {
  const el = document.createElement('div')
  host = el
  document.body.appendChild(el)
  await act(async () => {
    root = createRoot(el)
    root.render(
      <MemoryRouter>
        <SettingsAccountRoute />
      </MemoryRouter>,
    )
  })
  const form = await vi.waitFor(() => {
    const found = [...el.querySelectorAll('form')].find((f) => f.textContent?.includes('Disable'))
    expect(found).toBeDefined()
    return found!
  })
  await act(async () => {
    const input = form.querySelector('input')!
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(input, code)
    input.dispatchEvent(new Event('input', { bubbles: true }))
  })
  await act(async () => {
    form.requestSubmit()
    await new Promise((r) => setTimeout(r, 0))
  })
  return el
}

it('presents this browser with the code, and shows the wait', async () => {
  answer = () => json(429, { code: 'auth.login_delayed', detail: DELAYED })
  rememberDeviceToken('owner@example.test', 'dt1.owner')
  rememberDeviceToken('other@example.test', 'dt1.other')
  const el = await disableWith('123456')
  await vi.waitFor(() => expect(el.querySelector('.err')?.textContent).toBe(DELAYED))
  expect(sent).toEqual([{ code: '123456', device_token: 'dt1.owner' }])
})

// Two on 30c94085: the page took the refusal for one of its session, renewed
// it and sent the code again, and the server counts each.
it('makes one attempt of a wrong code', async () => {
  answer = () => json(401, { code: 'auth.invalid_totp', detail: 'Invalid authentication code' })
  const el = await disableWith('000000')
  await vi.waitFor(() =>
    expect(el.querySelector('.err')?.textContent).toBe('Invalid authentication code'),
  )
  expect(sent).toEqual([{ code: '000000', device_token: null }])
})
