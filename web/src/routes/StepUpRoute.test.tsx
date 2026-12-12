import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import { StepUpRoute } from './StepUpRoute'
import { clearSession, setSession } from '../auth/session'
import { clearWorkspacesCache } from '../auth/useWorkspaces'
import i18n from '../i18n'

// What the approval page promises (task 6568cd4d, docs/adr/0112), against a
// double of the API that holds the act's state and changes it as the server
// does:
// - the act is read as it will run: what it is in words, the method and
//   path, the workspace by its name, the authority headers, the body, and
//   when it expires; a body the server does not show is named by size and
//   digest;
// - Approve signs the server's options with the passkey and posts the
//   assertion; then the page says the terminal or app that asked can send
//   it again, and offers nothing more;
// - approved, used and expired acts are said plainly, without a button;
// - without a passkey, the page says where to register one.

const fetchMock = vi.hoisted(() => {
  const fn = vi.fn<(...args: unknown[]) => Promise<Response>>()
  globalThis.fetch = fn as unknown as typeof globalThis.fetch
  return fn
})

const WS = '00000000-0000-4000-8000-0000000000aa'
const SID = '00000000-0000-4000-8000-000000000051'
const SHA = 'b'.repeat(64)
const OPTIONS = {
  challenge: 'AAECAw',
  rpId: 'localhost',
  allowCredentials: [{ type: 'public-key', id: 'BAUG' }],
  userVerification: 'required',
}
const ASSERTION = {
  id: 'BAUG',
  rawId: 'BAUG',
  type: 'public-key',
  response: { clientDataJSON: 'Bw', authenticatorData: 'CA', signature: 'CQ' },
}

let status = 'waiting'
let hasPasskey = true
let body: string | null = '{\n  "name": "Renamed",\n  "expected_version": 3\n}'
let cancel = false
let approveRefusal: { code: string; detail: string } | null = null
const approvals: unknown[] = []

const credentialsGet = vi.fn(() => {
  if (cancel) return Promise.reject(new DOMException('cancelled', 'NotAllowedError'))
  return Promise.resolve({
    id: 'BAUG',
    rawId: new Uint8Array([4, 5, 6]).buffer,
    type: 'public-key',
    response: {
      clientDataJSON: new Uint8Array([7]).buffer,
      authenticatorData: new Uint8Array([8]).buffer,
      signature: new Uint8Array([9]).buffer,
      userHandle: null,
    },
  })
})
Object.defineProperty(navigator, 'credentials', {
  value: { get: credentialsGet },
  configurable: true,
})

function json(b: unknown, code = 200): Promise<Response> {
  return Promise.resolve(
    new Response(JSON.stringify(b), {
      status: code,
      headers: { 'content-type': 'application/json' },
    }),
  )
}

function held() {
  return {
    id: SID,
    status,
    method: 'PATCH',
    path: '/workspaces/me',
    route: 'patch_my_workspace',
    workspace_id: WS,
    authority: [
      ['x-workspace-id', WS],
      ['x-workspace-role', 'owner'],
    ],
    content_type: 'application/json',
    body,
    body_size: 2048,
    body_sha256: SHA,
    expires_at: '2026-12-12T10:10:00Z',
    options: status === 'waiting' && hasPasskey ? OPTIONS : null,
  }
}

function answer(): void {
  fetchMock.mockImplementation(async (input: unknown) => {
    const req = input as Request
    const path = new URL(req.url, 'http://t').pathname.replace(/^\/api/, '')
    if (req.method === 'GET' && path === '/workspaces') {
      return json([{ id: WS, name: 'Household', archived: false }])
    }
    if (req.method === 'GET' && path === `/step-up/${SID}`) return json(held())
    if (req.method === 'GET' && path.startsWith('/step-up/')) {
      return json({ code: 'step_up.not_found', detail: 'No act has this id.' }, 404)
    }
    if (req.method === 'POST' && path === `/step-up/${SID}/approve`) {
      approvals.push(await req.json())
      if (approveRefusal) return json(approveRefusal, 403)
      status = 'approved'
      return Promise.resolve(new Response(null, { status: 204 }))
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

async function mount(id = SID): Promise<void> {
  await act(async () => {
    root.render(
      <MemoryRouter initialEntries={[`/step-up/${id}`]}>
        <Routes>
          <Route path="/step-up/:id" element={<StepUpRoute />} />
        </Routes>
      </MemoryRouter>,
    )
  })
  await settle()
  await settle()
}

function approveButton(): HTMLButtonElement | null {
  return (
    [...host.querySelectorAll<HTMLButtonElement>('button')].find(
      (b) => b.textContent?.trim() === i18n.t('stepUp.approve'),
    ) ?? null
  )
}

async function click(el: HTMLElement): Promise<void> {
  await act(async () => {
    el.click()
  })
  await settle()
  await settle()
}

beforeEach(async () => {
  await i18n.changeLanguage('en')
  clearWorkspacesCache()
  setSession({ token: 't', workspaceId: WS })
  status = 'waiting'
  hasPasskey = true
  body = '{\n  "name": "Renamed",\n  "expected_version": 3\n}'
  cancel = false
  approveRefusal = null
  approvals.length = 0
  credentialsGet.mockClear()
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

describe('StepUpRoute', () => {
  it('reads the act as it will run', async () => {
    await mount()
    const text = host.textContent ?? ''
    expect(text).toContain('Patch my workspace')
    expect(text).toContain('PATCH /workspaces/me')
    expect(text).toContain('Household')
    expect(text).toContain(`${i18n.t('stepUp.headerRole')}: owner`)
    expect(text).toContain('x-workspace-role: owner')
    expect(host.querySelector('pre')?.textContent).toBe(body)
    expect(text).toContain(i18n.t('stepUp.status.waiting'))
    expect(text).toContain(i18n.t('stepUp.expires', { when: '' }).trim())
    expect(approveButton()).not.toBeNull()
  })

  it('does not offer to sign a body it does not show', async () => {
    body = null
    await mount()
    expect(host.querySelector('pre')).toBeNull()
    expect(host.textContent).toContain(i18n.t('stepUp.bodyGone'))
    expect(approveButton()).toBeNull()
  })

  it('approves with the passkey, then says the act can be sent again', async () => {
    await mount()
    await click(approveButton()!)
    expect(approvals).toEqual([{ assertion: ASSERTION }])
    const asked = (credentialsGet.mock.calls[0] as unknown as [CredentialRequestOptions])[0]
    const publicKey = asked.publicKey as PublicKeyCredentialRequestOptions
    expect(publicKey.userVerification).toBe('required')
    expect([...new Uint8Array(publicKey.challenge as ArrayBuffer)]).toEqual([0, 1, 2, 3])
    expect(host.textContent).toContain(i18n.t('stepUp.approved'))
    expect(host.textContent).toContain(i18n.t('stepUp.status.approved'))
    expect(approveButton()).toBeNull()
  })

  it('a cancelled prompt approves nothing', async () => {
    cancel = true
    await mount()
    await click(approveButton()!)
    expect(approvals).toEqual([])
    expect(host.querySelector('.error')?.textContent).toBe(i18n.t('stepUp.unsigned'))
    expect(approveButton()).not.toBeNull()
  })

  it('shows a refused approval', async () => {
    approveRefusal = { code: 'step_up.spent', detail: 'Approved, done or expired already.' }
    await mount()
    await click(approveButton()!)
    expect(host.querySelector('.error')?.textContent).toBe('Approved, done or expired already.')
    expect(host.textContent).not.toContain(i18n.t('stepUp.approved'))
  })

  it('without a passkey, says where to register one and offers no button', async () => {
    hasPasskey = false
    await mount()
    const link = host.querySelector<HTMLAnchorElement>('a[href="/settings#passkeys"]')
    expect(link?.textContent).toBe(i18n.t('stepUp.registerPasskey'))
    expect(approveButton()).toBeNull()
  })

  it('a passkey_none refusal of the approval says where to register one', async () => {
    approveRefusal = { code: 'step_up.passkey_none', detail: 'Register one.' }
    await mount()
    await click(approveButton()!)
    expect(host.querySelector('a[href="/settings#passkeys"]')).not.toBeNull()
  })

  for (const [state, key] of [
    ['approved', 'stepUp.status.approved'],
    ['used', 'stepUp.status.used'],
    ['expired', 'stepUp.status.expired'],
  ] as const) {
    it(`says plainly that the act is ${state}, without a button`, async () => {
      status = state
      await mount()
      expect(host.textContent).toContain(i18n.t(key))
      expect(approveButton()).toBeNull()
      expect(host.querySelector('a[href="/settings#passkeys"]')).toBeNull()
    })
  }

  it('an id that is not an act of yours reads as missing', async () => {
    await mount('00000000-0000-4000-8000-000000000099')
    expect(host.textContent).toContain(i18n.t('stepUp.missing'))
  })
})
