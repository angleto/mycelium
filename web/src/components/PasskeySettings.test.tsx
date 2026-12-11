import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { PasskeySettings } from './PasskeySettings'
import { clearSession, setSession } from '../auth/session'
import i18n from '../i18n'

// What the passkeys panel promises (docs/adr/0112, task 6568cd4d), against a
// double of the API that keeps the person's passkeys:
// - it lists them, and revokes one by id;
// - registering sends the password first, then the credential the
//   authenticator created over the server's options, in base64url, with the
//   name; the authenticator is asked to verify the person.

const fetchMock = vi.hoisted(() => {
  const fn = vi.fn<(...args: unknown[]) => Promise<Response>>()
  globalThis.fetch = fn as unknown as typeof globalThis.fetch
  return fn
})

const KEY = '00000000-0000-4000-8000-0000000000b1'
const CHALLENGE = '00000000-0000-4000-8000-0000000000c1'
const OPTIONS = {
  rp: { name: 'Mycelium', id: 'localhost' },
  user: { id: 'AQI', name: 'a@example.test', displayName: 'a@example.test' },
  challenge: 'AAECAw',
  pubKeyCredParams: [{ type: 'public-key', alg: -7 }],
  excludeCredentials: [],
  authenticatorSelection: { userVerification: 'required' },
}

let keys: { id: string; name: string; created_at: string; last_used_at: string | null }[] = []
const writes: { method: string; path: string; body: unknown }[] = []

function json(body: unknown, code = 200): Promise<Response> {
  return Promise.resolve(
    new Response(code === 204 ? null : JSON.stringify(body), {
      status: code,
      headers: { 'content-type': 'application/json' },
    }),
  )
}

const credentialsCreate = vi.fn(() =>
  Promise.resolve({
    id: 'BAUG',
    rawId: new Uint8Array([4, 5, 6]).buffer,
    type: 'public-key',
    response: {
      clientDataJSON: new Uint8Array([7]).buffer,
      attestationObject: new Uint8Array([8, 9]).buffer,
    },
  }),
)
Object.defineProperty(navigator, 'credentials', {
  value: { create: credentialsCreate },
  configurable: true,
})
Object.defineProperty(window, 'PublicKeyCredential', { value: function () {}, configurable: true })

function answer(): void {
  fetchMock.mockImplementation(async (input: unknown) => {
    const req = input as Request
    const path = new URL(req.url, 'http://t').pathname.replace(/^\/api/, '')
    if (req.method === 'GET' && path === '/passkeys') return json(keys)
    const body = req.method === 'DELETE' ? null : ((await req.json()) as unknown)
    writes.push({ method: req.method, path, body })
    if (path === '/passkeys/begin') return json({ challenge_id: CHALLENGE, options: OPTIONS })
    if (req.method === 'POST' && path === '/passkeys') {
      const k = { id: KEY, name: 'laptop', created_at: '2026-12-11T10:00:00Z', last_used_at: null }
      keys = [k]
      return json(k, 201)
    }
    if (req.method === 'DELETE') {
      keys = []
      return json(null, 204)
    }
    return json({})
  })
}

let host: HTMLDivElement
let root: Root

async function settle(): Promise<void> {
  await act(async () => {
    await new Promise((r) => setTimeout(r, 0))
  })
}

async function mount(): Promise<void> {
  await act(async () => {
    root.render(<PasskeySettings />)
  })
  await settle()
  await settle()
}

function buttonNamed(name: string): HTMLButtonElement {
  const el = [...host.querySelectorAll<HTMLButtonElement>('button')].find(
    (b) => b.textContent?.trim() === name,
  )
  if (!el) throw new Error(`no button named "${name}"`)
  return el
}

async function type(input: HTMLInputElement, value: string): Promise<void> {
  await act(async () => {
    const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')?.set
    setter?.call(input, value)
    input.dispatchEvent(new Event('input', { bubbles: true }))
  })
}

beforeEach(async () => {
  await i18n.changeLanguage('en')
  setSession({ token: 't', workspaceId: '00000000-0000-4000-8000-0000000000aa' })
  keys = []
  writes.length = 0
  credentialsCreate.mockClear()
  answer()
  host = document.createElement('div')
  document.body.appendChild(host)
  root = createRoot(host)
})

afterEach(() => {
  act(() => root.unmount())
  host.remove()
  clearSession()
  fetchMock.mockReset()
})

describe('PasskeySettings', () => {
  it('registers a passkey after the password, and lists it', async () => {
    await mount()
    expect(host.textContent).toContain(i18n.t('passkeys.none'))
    await act(async () => buttonNamed(i18n.t('passkeys.add')).click())
    const [name, password] = [...host.querySelectorAll<HTMLInputElement>('input')]
    await type(name, 'laptop')
    await type(password, 'my password')
    await act(async () => {
      host.querySelector('form')?.requestSubmit()
    })
    await settle()
    await settle()
    expect(writes).toEqual([
      { method: 'POST', path: '/passkeys/begin', body: { password: 'my password' } },
      {
        method: 'POST',
        path: '/passkeys',
        body: {
          challenge_id: CHALLENGE,
          name: 'laptop',
          credential: {
            id: 'BAUG',
            rawId: 'BAUG',
            type: 'public-key',
            response: { clientDataJSON: 'Bw', attestationObject: 'CAk' },
          },
        },
      },
    ])
    const asked = (credentialsCreate.mock.calls[0] as unknown as [CredentialCreationOptions])[0]
    const publicKey = asked.publicKey as PublicKeyCredentialCreationOptions
    expect(publicKey.authenticatorSelection?.userVerification).toBe('required')
    expect([...new Uint8Array(publicKey.challenge as ArrayBuffer)]).toEqual([0, 1, 2, 3])
    expect([...new Uint8Array(publicKey.user.id as ArrayBuffer)]).toEqual([1, 2])
    expect(host.textContent).toContain('laptop')
  })

  it('revokes a passkey by id', async () => {
    keys = [{ id: KEY, name: 'old phone', created_at: '2026-12-01T10:00:00Z', last_used_at: null }]
    await mount()
    expect(host.textContent).toContain('old phone')
    await act(async () => buttonNamed(i18n.t('passkeys.revoke')).click())
    await settle()
    await settle()
    expect(writes).toEqual([{ method: 'DELETE', path: `/passkeys/${KEY}`, body: null }])
    expect(host.textContent).toContain(i18n.t('passkeys.none'))
  })
})
