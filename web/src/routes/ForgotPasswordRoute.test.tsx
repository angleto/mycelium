import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { MemoryRouter } from 'react-router-dom'
import i18n from 'i18next'
import { ForgotPasswordRoute } from './ForgotPasswordRoute'
import '../i18n'

// What the page promises, against a double of the API (task 00e6eb46):
// - an accepted request shows the neutral "done" message, whatever the
//   address, because the server answers the same for every address;
// - a refusal from the per-origin throttle (429 auth.rate_limited) says
//   nothing about the address and is shown as the server words it, never as
//   "done": a person told the mail left would wait for one that never comes.
// Observed on 2026-12-18 against the page as on 2.6 at a0994649: the refusal
// test failed (the page said "done" on a 429), the accepted one passed.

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
        <ForgotPasswordRoute />
      </MemoryRouter>,
    )
  })
  return el
}

async function submit(el: HTMLDivElement): Promise<void> {
  const input = el.querySelector<HTMLInputElement>('input[type="email"]')!
  await act(async () => {
    const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!
    setter.call(input, 'someone@example.test')
    input.dispatchEvent(new Event('input', { bubbles: true }))
  })
  const button = [...el.querySelectorAll('button')].find(
    (b) => b.textContent === i18n.t('forgot.submit'),
  )!
  await act(async () => {
    button.click()
    await new Promise((r) => setTimeout(r, 0))
  })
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

describe('ForgotPasswordRoute', () => {
  it('shows the neutral done message when the request is accepted', async () => {
    fetchMock.mockResolvedValue(new Response(null, { status: 204 }))
    const el = await render()
    await submit(el)
    expect(el.textContent).toContain(i18n.t('forgot.done'))
  })

  it('shows the refusal, not done, when the network is over its budget', async () => {
    const detail = 'Too many requests from your network; retry later'
    fetchMock.mockResolvedValue(
      new Response(JSON.stringify({ code: 'auth.rate_limited', detail }), {
        status: 429,
        headers: { 'content-type': 'application/json' },
      }),
    )
    const el = await render()
    await submit(el)
    expect(el.textContent).toContain(detail)
    expect(el.textContent).not.toContain(i18n.t('forgot.done'))
  })
})
