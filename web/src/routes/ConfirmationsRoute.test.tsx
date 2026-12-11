import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import { ConfirmationRoute } from './ConfirmationsRoute'
import { clearSession, setSession } from '../auth/session'
import i18n from '../i18n'

// What the confirmation page promises (task 6568cd4d), against a double of
// the API that holds the proposal's state and changes it as the server does:
// - the act is read in words: each argument by its label, each object by
//   its title, and who proposed it; never the raw arguments;
// - Confirm asks the server for a passkey challenge for this proposal, has
//   the authenticator sign it, and sends back the digest of the arguments
//   the page showed with the challenge and the assertion; Decline sends the
//   id (docs/adr/0112, decision of 2026-12-11 on the task);
// - without a passkey, the page says where to register one; a signature the
//   person cancelled confirms nothing;
// - a refusal (the object changed) is shown, and the page reloads;
// - once decided, the buttons are gone.

const fetchMock = vi.hoisted(() => {
  const fn = vi.fn<(...args: unknown[]) => Promise<Response>>()
  globalThis.fetch = fn as unknown as typeof globalThis.fetch
  return fn
})

const WS = '00000000-0000-4000-8000-0000000000aa'
const CID = '00000000-0000-4000-8000-000000000001'
const TASK = '00000000-0000-4000-8000-000000000002'
const DIGEST = 'a'.repeat(64)

let status = 'pending'
let refuse = false
let noPasskey = false
let cancel = false
const CHALLENGE = '00000000-0000-4000-8000-0000000000c1'
const OPTIONS = {
  challenge: 'AAECAw',
  rpId: 'localhost',
  allowCredentials: [{ type: 'public-key', id: 'BAUG' }],
  userVerification: 'required',
}
// What navigator.credentials.get answers here: the bytes a platform
// authenticator returns, which the page sends as base64url.
const ASSERTION = {
  id: 'BAUG',
  rawId: 'BAUG',
  type: 'public-key',
  response: { clientDataJSON: 'Bw', authenticatorData: 'CA', signature: 'CQ' },
}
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
const writes: { path: string; body: Record<string, unknown> }[] = []

function json(body: unknown, code = 200): Promise<Response> {
  return Promise.resolve(
    new Response(JSON.stringify(body), {
      status: code,
      headers: { 'content-type': 'application/json' },
    }),
  )
}

function proposal() {
  return {
    id: CID,
    operation: 'tasks.set_budget',
    summary: "Set a task's budget",
    description: 'Set what a task may spend.',
    fields: [
      {
        name: 'task_id',
        label: 'Task',
        value: null,
        objects: [{ id: TASK, label: 'Import the invoices' }],
      },
      { name: 'tokens', label: 'Model tokens; null: no limit.', value: '1000', objects: [] },
    ],
    params_digest: DIGEST,
    proposed_by: 'a model connected over MCP stdio with your session',
    created_at: '2026-12-08T10:00:00Z',
    expires_at: '2026-12-08T10:30:00Z',
    status,
  }
}

function answer(): void {
  fetchMock.mockImplementation(async (input: unknown) => {
    const req = input as Request
    const path = new URL(req.url, 'http://t').pathname.replace(/^\/api/, '')
    if (req.method === 'GET' && path === `/confirmations/${CID}`) return json(proposal())
    if (req.method === 'POST' && path.startsWith('/confirmations/')) {
      const body = (await req.json()) as Record<string, unknown>
      writes.push({ path, body })
      if (path === '/confirmations/challenge') {
        if (noPasskey) {
          return json(
            { code: 'confirmation.passkey_none', detail: 'Register one in Settings, Passkeys.' },
            403,
          )
        }
        return json({ challenge_id: CHALLENGE, options: OPTIONS })
      }
      if (refuse) {
        return json(
          { code: 'confirmation.target_changed', detail: 'It changed since it was proposed.' },
          409,
        )
      }
      status = path.endsWith('/confirm') ? 'confirmed' : 'declined'
      return json({ id: CID, operation: 'tasks.set_budget', status, result: null })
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
    root.render(
      <MemoryRouter initialEntries={[`/confirmations/${CID}?workspace=${WS}`]}>
        <Routes>
          <Route path="/confirmations/:id" element={<ConfirmationRoute />} />
        </Routes>
      </MemoryRouter>,
    )
  })
  await settle()
  await settle()
}

function buttons(): HTMLElement[] {
  const group = [...host.querySelectorAll<HTMLElement>('[role="group"]')].find(
    (g) => g.getAttribute('aria-label') === i18n.t('confirmations.actions'),
  )
  return group ? [...group.querySelectorAll<HTMLElement>('button')] : []
}

function button(name: string): HTMLElement {
  const el = buttons().find((b) => b.textContent?.trim() === name)
  if (!el) throw new Error(`no button named "${name}"`)
  return el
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
  setSession({ token: 't', workspaceId: WS })
  status = 'pending'
  refuse = false
  noPasskey = false
  cancel = false
  writes.length = 0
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

describe('ConfirmationRoute', () => {
  it('reads the act in words, with who proposed it', async () => {
    await mount()
    const text = host.textContent ?? ''
    expect(text).toContain("Set a task's budget")
    expect(text).toContain('Import the invoices')
    expect(text).toContain('Model tokens; null: no limit.')
    expect(text).toContain('1000')
    expect(text).toContain('a model connected over MCP stdio with your session')
    expect(text).not.toContain(DIGEST)
    expect(text).not.toContain('"task_id"')
    expect(buttons().map((b) => b.textContent?.trim())).toEqual([
      i18n.t('confirmations.confirm'),
      i18n.t('confirmations.decline'),
    ])
  })

  it('confirms the arguments it showed, and then offers nothing more', async () => {
    await mount()
    await click(button(i18n.t('confirmations.confirm')))
    expect(writes).toEqual([
      { path: '/confirmations/challenge', body: { confirmation_id: CID } },
      {
        path: '/confirmations/confirm',
        body: {
          confirmation_id: CID,
          params_digest: DIGEST,
          challenge_id: CHALLENGE,
          assertion: ASSERTION,
        },
      },
    ])
    // The authenticator was asked to verify the person, over the server's
    // challenge, with the person's own credentials.
    const asked = (credentialsGet.mock.calls[0] as unknown as [CredentialRequestOptions])[0]
    const publicKey = asked.publicKey as PublicKeyCredentialRequestOptions
    expect(publicKey.userVerification).toBe('required')
    expect([...new Uint8Array(publicKey.challenge as ArrayBuffer)]).toEqual([0, 1, 2, 3])
    expect(host.textContent).toContain(i18n.t('confirmations.done.confirmed'))
    expect(buttons()).toEqual([])
  })

  it('without a passkey, says where to register one and confirms nothing', async () => {
    noPasskey = true
    await mount()
    await click(button(i18n.t('confirmations.confirm')))
    expect(writes.map((w) => w.path)).toEqual(['/confirmations/challenge'])
    expect(credentialsGet).not.toHaveBeenCalled()
    const link = host.querySelector<HTMLAnchorElement>('a[href="/settings#passkeys"]')
    expect(link?.textContent).toBe(i18n.t('confirmations.registerPasskey'))
    expect(host.textContent).toContain(i18n.t('confirmations.status.pending'))
  })

  it('a signature the person cancels confirms nothing', async () => {
    cancel = true
    await mount()
    await click(button(i18n.t('confirmations.confirm')))
    expect(writes.map((w) => w.path)).toEqual(['/confirmations/challenge'])
    expect(host.querySelector('.error')?.textContent).toBe(i18n.t('confirmations.unsigned'))
    expect(host.textContent).toContain(i18n.t('confirmations.status.pending'))
  })

  it('declines by id', async () => {
    await mount()
    await click(button(i18n.t('confirmations.decline')))
    expect(writes).toEqual([{ path: '/confirmations/decline', body: { confirmation_id: CID } }])
    expect(host.textContent).toContain(i18n.t('confirmations.status.declined'))
  })

  it('shows a refusal and keeps the act pending', async () => {
    refuse = true
    await mount()
    await click(button(i18n.t('confirmations.confirm')))
    expect(host.textContent).toContain(i18n.t('confirmations.status.pending'))
    expect(host.querySelector('.error')).not.toBeNull()
  })
})
