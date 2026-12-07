import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { MemoryRouter } from 'react-router-dom'
import { NotificationsRoute } from './NotificationsRoute'
import { clearSession, setSession } from '../auth/session'
import '../i18n'
import i18n from '../i18n'

// Enabling browser push on a browser whose subscription is another
// person's (task fcdd05c4, docs/adr/0105). The server never hands a device
// over to a second person: it answers 409. The page then drops this
// browser's subscription, makes a new one, and registers that, so the
// person who is signed in gets a device of their own and the previous one
// keeps nothing of theirs here. Any other refusal is shown, and the browser's
// subscription is left alone.

const fetchMock = vi.hoisted(() => {
  const fn = vi.fn<(...args: unknown[]) => Promise<Response>>()
  globalThis.fetch = fn as unknown as typeof globalThis.fetch
  return fn
})

const OLD = 'https://fcm.googleapis.com/fcm/send/previous-person'
const NEW = 'https://fcm.googleapis.com/fcm/send/signed-in-person'
const KEYS = { p256dh: 'BNcR', auth: 'tBHI' }

type FakeSub = { endpoint: string; unsubscribe: ReturnType<typeof vi.fn>; toJSON: () => unknown }

function fakeSub(endpoint: string): FakeSub {
  return {
    endpoint,
    unsubscribe: vi.fn(() => Promise.resolve(true)),
    toJSON: () => ({ endpoint, keys: KEYS, expirationTime: null }),
  }
}

let current: FakeSub | null
let previous: FakeSub
let fresh: FakeSub
const subscribe = vi.fn(() => {
  current = fresh
  return Promise.resolve(fresh)
})
let subscribeAnswers: number[]
const registered: string[] = []

function json(body: unknown, status = 200): Promise<Response> {
  return Promise.resolve(
    new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } }),
  )
}

function urlOf(input: unknown): string {
  if (typeof input === 'string') return input
  if (input instanceof Request) return input.url
  return String(input)
}

async function route(input: unknown, init?: RequestInit): Promise<Response> {
  const url = urlOf(input)
  if (url.endsWith('/notifications/push/vapid-public-key')) {
    return json({ configured: true, public_key: 'BAAA' })
  }
  if (url.endsWith('/notifications/push/subscribe')) {
    const body = JSON.parse(String(init?.body ?? (input as Request).body ?? '{}')) as {
      endpoint: string
    }
    registered.push(body.endpoint)
    const status = subscribeAnswers.shift() ?? 204
    return status === 204
      ? Promise.resolve(new Response(null, { status }))
      : json({ code: status === 409 ? 'notification.push_endpoint_taken' : 'x' }, status)
  }
  const method = init?.method ?? (input instanceof Request ? input.method : 'GET')
  if (url.includes('/notifications/prefs') && method === 'PUT') {
    return json({ user_id: 'u', channel: 'webpush', enabled: true, target: '' })
  }
  return json([])
}

let host: HTMLDivElement
let root: Root

async function settle(): Promise<void> {
  for (let i = 0; i < 5; i++) {
    await act(async () => {
      await new Promise((r) => setTimeout(r, 0))
    })
  }
}

function enableButton(): HTMLButtonElement {
  const button = [...host.querySelectorAll('button')].find(
    (b) => b.textContent === 'Enable on this device',
  )
  if (!button) throw new Error('no enable button')
  return button
}

beforeEach(async () => {
  await i18n.changeLanguage('en')
  setSession({ token: 't', workspaceId: '00000000-0000-4000-8000-000000000001' })
  registered.length = 0
  subscribe.mockClear()
  previous = fakeSub(OLD)
  current = previous
  fresh = fakeSub(NEW)
  subscribeAnswers = []
  fetchMock.mockImplementation((input, init) => route(input, init as RequestInit | undefined))
  vi.stubGlobal('PushManager', function PushManager() {})
  vi.stubGlobal('Notification', { permission: 'granted', requestPermission: vi.fn() })
  Object.defineProperty(navigator, 'serviceWorker', {
    configurable: true,
    value: {
      ready: Promise.resolve({
        pushManager: { getSubscription: () => Promise.resolve(current), subscribe },
      }),
    },
  })
  host = document.createElement('div')
  document.body.appendChild(host)
  root = createRoot(host)
})

afterEach(() => {
  act(() => root.unmount())
  host.remove()
  fetchMock.mockReset()
  vi.unstubAllGlobals()
  clearSession()
})

async function mountAndEnable(): Promise<void> {
  // The page reads "enabled" off the browser on mount; start from a browser
  // that shows nothing, then hand it the previous person's subscription when
  // the person presses enable, as a shared browser would.
  const held = current
  current = null
  await act(async () => {
    root.render(
      <MemoryRouter>
        <NotificationsRoute />
      </MemoryRouter>,
    )
  })
  await settle()
  current = held
  await act(async () => {
    enableButton().click()
  })
  await settle()
}

describe('NotificationsRoute browser push', () => {
  it('on 409 drops the browser subscription, makes a new one and registers it', async () => {
    subscribeAnswers = [409, 204]
    await mountAndEnable()
    expect(registered).toEqual([OLD, NEW])
    expect(previous.unsubscribe).toHaveBeenCalledTimes(1)
    expect(subscribe).toHaveBeenCalledTimes(1)
    expect(host.textContent).toContain('enabled on this device')
  })

  it('registers the browser subscription as it is when the server takes it', async () => {
    subscribeAnswers = [204]
    await mountAndEnable()
    expect(registered).toEqual([OLD])
    expect(previous.unsubscribe).not.toHaveBeenCalled()
    expect(subscribe).not.toHaveBeenCalled()
  })

  it('on another refusal leaves the browser subscription alone and says so', async () => {
    subscribeAnswers = [422]
    await mountAndEnable()
    expect(registered).toEqual([OLD])
    expect(previous.unsubscribe).not.toHaveBeenCalled()
    expect(subscribe).not.toHaveBeenCalled()
    expect(host.textContent).toContain('not enabled on this device')
  })
})
