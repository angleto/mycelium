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
  setSession({ token: 'access', workspaceId: 'ws-1' })
  fetchMock.mockImplementation(async (input) => {
    const request = input instanceof Request ? input : new Request(input as string)
    switch (new URL(request.url, 'http://localhost').pathname) {
      case '/api/auth/me':
        return json(200, { user_id: 'u', email: 'Owner@example.test' })
      case '/api/mfa/status':
        return json(200, { enabled: true, pending: false, backup_codes_remaining: 10 })
      case '/api/mfa/disable':
        sent.push(await request.json())
        return json(429, { code: 'auth.login_delayed', detail: DELAYED })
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

it('presents this browser with the code, and shows the wait', async () => {
  rememberDeviceToken('owner@example.test', 'dt1.owner')
  rememberDeviceToken('other@example.test', 'dt1.other')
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
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(input, '123456')
    input.dispatchEvent(new Event('input', { bubbles: true }))
  })
  await act(async () => {
    form.requestSubmit()
    await new Promise((r) => setTimeout(r, 0))
  })
  await vi.waitFor(() => expect(sent).toHaveLength(1))
  expect(sent[0]).toEqual({ code: '123456', device_token: 'dt1.owner' })
  await vi.waitFor(() => expect(el.querySelector('.err')?.textContent).toBe(DELAYED))
})
