import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { BrowserRouter } from 'react-router-dom'
import i18n from 'i18next'
import { ResetPasswordRoute } from './ResetPasswordRoute'
import '../i18n'

// The token of the mailed link is in the fragment, which no server on the way
// is sent (task ea300343). Observed on 983e654b, whose page read the query: the
// first and the third test failed, the token sent being empty.

const fetchMock = vi.hoisted(() => {
  const fn = vi.fn<(...args: unknown[]) => Promise<Response>>()
  globalThis.fetch = fn as unknown as typeof globalThis.fetch
  return fn
})

let root: Root | null = null
let host: HTMLDivElement | null = null

async function open(link: string): Promise<HTMLDivElement> {
  window.history.replaceState(null, '', link)
  const el = document.createElement('div')
  host = el
  document.body.appendChild(el)
  await act(async () => {
    root = createRoot(el)
    root.render(
      <BrowserRouter>
        <ResetPasswordRoute />
      </BrowserRouter>,
    )
  })
  return el
}

async function submit(el: HTMLDivElement, password: string): Promise<void> {
  const input = el.querySelector<HTMLInputElement>('input[type="password"]')!
  await act(async () => {
    const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!
    setter.call(input, password)
    input.dispatchEvent(new Event('input', { bubbles: true }))
  })
  await act(async () => {
    el.querySelector<HTMLButtonElement>('button[type="submit"]')!.click()
    await new Promise((r) => setTimeout(r, 0))
  })
}

const bodies = () =>
  Promise.all(fetchMock.mock.calls.map(([r]) => (r as Request).clone().json() as Promise<unknown>))

beforeEach(async () => {
  await i18n.changeLanguage('en')
  fetchMock.mockImplementation(async () => new Response(null, { status: 204 }))
})

afterEach(() => {
  act(() => root?.unmount())
  root = null
  host?.remove()
  host = null
  fetchMock.mockReset()
})

describe('ResetPasswordRoute', () => {
  it('sends the token of the fragment in the body', async () => {
    const el = await open('/reset-password#token=raw-token_1')
    await submit(el, 'new-strong-456')
    expect(await bodies()).toEqual([{ token: 'raw-token_1', new_password: 'new-strong-456' }])
    expect(el.querySelector('.ok')?.textContent).toBe(i18n.t('reset.done'))
  })

  it('says a link without one is no use, before a password is typed', async () => {
    for (const link of ['/reset-password', '/reset-password?token=raw-token_1']) {
      const el = await open(link)
      expect(el.querySelector('input')).toBeNull()
      expect(el.querySelector('.err')?.textContent).toBe(i18n.t('reset.noToken'))
      expect(el.querySelector('a')?.getAttribute('href')).toBe('/forgot-password')
      act(() => root?.unmount())
      el.remove()
    }
  })

  it('starts again with a second link opened in the same tab', async () => {
    const el = await open('/reset-password#token=first')
    await submit(el, 'new-strong-456')
    await act(async () => {
      window.location.hash = '#token=second'
      await new Promise((r) => setTimeout(r, 50))
    })
    expect(el.querySelector('.ok')).toBeNull()
    await submit(el, 'other-strong-789')
    expect((await bodies()).at(-1)).toEqual({ token: 'second', new_password: 'other-strong-789' })
  })
})
