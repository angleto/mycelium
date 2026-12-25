import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { MemoryRouter } from 'react-router-dom'
import i18n from 'i18next'
import { RegisterRoute } from './RegisterRoute'
import '../i18n'

// A signup whose address must be confirmed is answered alike for a new address
// and for one that has an account (task f5a8f50a): the body below is that one
// answer, compared byte for byte in api/tests/test_signup_known_address.py, so
// the page has one message for both. Where nothing is confirmed a known address
// is refused, and the page says it as the server words it. On 983e654b the
// known address was a 500, "internal error".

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

let root: Root | null = null
let host: HTMLDivElement | null = null

async function register(): Promise<HTMLDivElement> {
  const el = document.createElement('div')
  host = el
  document.body.appendChild(el)
  await act(async () => {
    root = createRoot(el)
    root.render(
      <MemoryRouter>
        <RegisterRoute />
      </MemoryRouter>,
    )
  })
  const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!
  await act(async () => {
    for (const [type, value] of [
      ['email', 'someone@example.test'],
      ['password', 'pw-strong-123'],
    ]) {
      const input = el.querySelector<HTMLInputElement>(`input[type="${type}"]`)!
      setter.call(input, value)
      input.dispatchEvent(new Event('input', { bubbles: true }))
    }
  })
  await act(async () => {
    el.querySelector<HTMLButtonElement>('button[type="submit"]')!.click()
    await new Promise((r) => setTimeout(r, 0))
  })
  return el
}

beforeEach(async () => {
  await i18n.changeLanguage('en')
})

afterEach(() => {
  act(() => root?.unmount())
  root = null
  host?.remove()
  host = null
  fetchMock.mockReset()
})

describe('RegisterRoute', () => {
  it('says to read the mail, whether or not the address had an account', async () => {
    fetchMock.mockResolvedValue(
      json(200, {
        user_id: null,
        workspace_id: null,
        token: null,
        refresh_token: null,
        email_verification_required: true,
        device_token: null,
      }),
    )
    const el = await register()
    expect(el.querySelector('.ok')?.textContent).toBe(i18n.t('register.checkEmail'))
    expect(el.querySelector('.err')).toBeNull()
  })

  it('shows the refusal of a known address where nothing is confirmed', async () => {
    const detail = 'This address already has an account: sign in, or choose a new password'
    fetchMock.mockResolvedValue(json(409, { code: 'auth.address_taken', detail }))
    const el = await register()
    expect(el.querySelector('.err')?.textContent).toBe(detail)
  })
})
