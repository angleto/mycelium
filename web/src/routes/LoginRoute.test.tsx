import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { MemoryRouter } from 'react-router-dom'
import i18n from 'i18next'
import { LoginRoute } from './LoginRoute'
import { deviceTokenFor, rememberDeviceToken } from '../auth/deviceTokens'
import '../i18n'

// What the login form promises about failed sign-ins (docs/adr/0128), against
// a double of the API:
// - the device token this browser holds for the address goes with the login,
//   whatever case the address is typed in, and no other address's does;
// - a wait or a refusal for the address is shown as the server words it.
// Observed on 2026-12-18 against the page on the auth-throttle line at
// 2ac13e4f: both LoginRoute tests failed, the login carrying no device_token.

const fetchMock = vi.hoisted(() => {
  const fn = vi.fn<(...args: unknown[]) => Promise<Response>>()
  globalThis.fetch = fn as unknown as typeof globalThis.fetch
  return fn
})

let root: Root | null = null
let host: HTMLDivElement | null = null

async function render(): Promise<HTMLDivElement> {
  const el = document.createElement('div')
  host = el
  document.body.appendChild(el)
  await act(async () => {
    root = createRoot(el)
    root.render(
      <MemoryRouter>
        <LoginRoute />
      </MemoryRouter>,
    )
  })
  return el
}

function type(input: HTMLInputElement, value: string): void {
  const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!
  setter.call(input, value)
  input.dispatchEvent(new Event('input', { bubbles: true }))
}

async function signIn(el: HTMLDivElement, email: string): Promise<void> {
  await act(async () => {
    type(el.querySelector<HTMLInputElement>('input[type="email"]')!, email)
    type(el.querySelector<HTMLInputElement>('input[type="password"]')!, 'pw-strong-123')
  })
  await act(async () => {
    el.querySelector<HTMLFormElement>('form')!.requestSubmit()
    await new Promise((r) => setTimeout(r, 0))
  })
}

async function sentBody(): Promise<Record<string, unknown>> {
  const req = fetchMock.mock.calls[0]![0] as Request
  return (await req.clone().json()) as Record<string, unknown>
}

const REFUSED = 'Wrong email or password. If you have just signed up, confirm your address first'
const DELAYED = 'Too many failed attempts for this address; try again in 30 seconds'

beforeEach(async () => {
  localStorage.clear()
  await i18n.changeLanguage('en')
  fetchMock.mockResolvedValue(
    new Response(
      JSON.stringify({ code: 'auth.login_delayed', detail: DELAYED, params: { retry_after: 30 } }),
      { status: 429, headers: { 'content-type': 'application/json' } },
    ),
  )
})

afterEach(() => {
  act(() => root?.unmount())
  root = null
  host?.remove()
  host = null
  fetchMock.mockReset()
  localStorage.clear()
})

describe('deviceTokens', () => {
  it('keeps one token per address, case-insensitively, and ignores an empty one', () => {
    rememberDeviceToken('Owner@Example.test', 'dt1.a')
    rememberDeviceToken('other@example.test', 'dt1.b')
    rememberDeviceToken('owner@example.test', null)
    expect(deviceTokenFor(' owner@example.TEST ')).toBe('dt1.a')
    expect(deviceTokenFor('other@example.test')).toBe('dt1.b')
    expect(deviceTokenFor('nobody@example.test')).toBeUndefined()
  })
})

describe('LoginRoute', () => {
  it('sends the token held for the address typed, and shows the wait as worded', async () => {
    rememberDeviceToken('owner@example.test', 'dt1.owner')
    rememberDeviceToken('other@example.test', 'dt1.other')
    const el = await render()
    await signIn(el, 'Owner@example.test')
    expect((await sentBody()).device_token).toBe('dt1.owner')
    expect(el.textContent).toContain(DELAYED)
  })

  it('offers the confirmation mail again whenever the credentials are refused', async () => {
    // The page used to wait for a 403 of its own, which told a stranger that the
    // address had no account before their signup (task 6cdb534f).
    const el = await render()
    const offer = () => [...el.querySelectorAll('button')].find((b) => b.textContent === 'Resend verification email')
    await signIn(el, 'new@example.test')
    expect(offer()).toBeUndefined()
    fetchMock.mockResolvedValue(
      new Response(JSON.stringify({ code: 'auth.invalid_credentials', detail: REFUSED }), {
        status: 401,
        headers: { 'content-type': 'application/json' },
      }),
    )
    await signIn(el, 'new@example.test')
    expect(el.textContent).toContain(REFUSED)
    expect(offer()).toBeDefined()
  })

  it('sends no token for an address this browser never signed in to', async () => {
    rememberDeviceToken('other@example.test', 'dt1.other')
    const el = await render()
    await signIn(el, 'new@example.test')
    expect((await sentBody()).device_token).toBeNull()
  })
})
