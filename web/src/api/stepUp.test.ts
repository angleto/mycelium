import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { api, authFetch } from './client'
import { clearSession, setAdminMode, setSession, setWorkspaceRole } from '../auth/session'

// What the client promises about a person's reserved write (task 6568cd4d,
// docs/adr/0112), against a double of the server that answers as the step-up
// gate does: the first send of a reserved write is refused with 403
// ``step_up.required`` and the options to sign it with; the approval takes
// the assertion; the resend runs only if it names the approval.
// - the client signs with the browser's passkey, approves, and sends the
//   ORIGINAL request again, the same method, URL, body and authority
//   headers, plus the approval's id;
// - a prompt the person cancels, or a refusal without options, comes back
//   to the caller as the 403 it was;
// - it asks at most once: a resend refused again comes back as it is;
// - an approval the server refuses comes back as that refusal.

const fetchMock = vi.hoisted(() => {
  const fn = vi.fn<(...args: unknown[]) => Promise<Response>>()
  globalThis.fetch = fn as unknown as typeof globalThis.fetch
  return fn
})

const WS = '00000000-0000-4000-8000-0000000000aa'
const SID = '00000000-0000-4000-8000-000000000051'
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

let cancel = false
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

type Sent = {
  method: string
  path: string
  headers: Headers
  body: string
  contentType: string
}

// What the server received, in order, each body read as text.
const sent: Sent[] = []
let options: typeof OPTIONS | null = OPTIONS
let refuseResend = false
let refuseApproval = false

function json(body: unknown, code = 200): Response {
  return new Response(JSON.stringify(body), {
    status: code,
    headers: { 'content-type': 'application/json' },
  })
}

function required(): Response {
  return json(
    {
      code: 'step_up.required',
      detail: 'Approve it with your passkey.',
      correlation_id: 'c1',
      params: {
        step_up_id: SID,
        approve_url: `http://localhost/step-up/${SID}`,
        expires_at: '2026-12-12T10:10:00Z',
        options,
      },
    },
    403,
  )
}

function answer(): void {
  fetchMock.mockImplementation(async (input: unknown, init?: unknown) => {
    // openapi-fetch and the middleware send a Request; authFetch sends a
    // URL and an init. Read both the same way.
    const req = input instanceof Request ? input : new Request(String(input), init as RequestInit)
    const url = new URL(req.url, 'http://t')
    const path = url.pathname.replace(/^\/api/, '') + url.search
    // A client that asks again and again would never fail a test, only
    // hang it: past any plausible count, the double refuses to answer.
    if (sent.length >= 6) throw new Error('the client keeps sending')
    sent.push({
      method: req.method,
      path,
      headers: new Headers(req.headers),
      body: await req.text(),
      contentType: req.headers.get('content-type') ?? '',
    })
    if (path === `/step-up/${SID}/approve`) {
      if (refuseApproval) {
        return json({ code: 'step_up.spent', detail: 'Approved, done or expired already.' }, 403)
      }
      return new Response(null, { status: 204 })
    }
    const approved = req.headers.get('x-mycelium-step-up') === SID
    if (approved && !refuseResend) return json({ ok: true })
    return required()
  })
}

beforeEach(() => {
  setSession({ token: 't', workspaceId: WS })
  setAdminMode(true)
  setWorkspaceRole('owner')
  cancel = false
  options = OPTIONS
  refuseResend = false
  refuseApproval = false
  sent.length = 0
  credentialsGet.mockClear()
  answer()
})

afterEach(() => {
  setAdminMode(false)
  setWorkspaceRole('')
  clearSession()
  fetchMock.mockReset()
})

function patchWorkspace() {
  return api.PATCH('/workspaces/me', {
    params: { header: { 'x-workspace-id': WS } },
    body: { name: 'Renamed', expected_version: 3 },
  })
}

const AUTHORITY = ['x-workspace-id', 'x-admin-mode', 'x-workspace-role']

describe('the typed client and a reserved write', () => {
  it('signs, approves, and sends the same request again naming the approval', async () => {
    const { data, error, response } = await patchWorkspace()
    expect(error).toBeUndefined()
    expect(response.status).toBe(200)
    expect(data).toEqual({ ok: true })
    expect(sent.map((s) => `${s.method} ${s.path}`)).toEqual([
      'PATCH /workspaces/me',
      `POST /step-up/${SID}/approve`,
      'PATCH /workspaces/me',
    ])
    const [first, approval, again] = sent
    expect(JSON.parse(approval.body)).toEqual({ assertion: ASSERTION })
    expect(again.body).toBe(first.body)
    expect(again.body).toBe(JSON.stringify({ name: 'Renamed', expected_version: 3 }))
    for (const h of AUTHORITY) {
      expect(again.headers.get(h)).toBe(first.headers.get(h))
      expect(first.headers.get(h)).toBeTruthy()
    }
    expect(first.headers.get('x-mycelium-step-up')).toBeNull()
    expect(again.headers.get('x-mycelium-step-up')).toBe(SID)
    // The authenticator was asked over the server's challenge.
    expect(credentialsGet).toHaveBeenCalledTimes(1)
    const asked = (credentialsGet.mock.calls[0] as unknown as [CredentialRequestOptions])[0]
    const publicKey = asked.publicKey as PublicKeyCredentialRequestOptions
    expect([...new Uint8Array(publicKey.challenge as ArrayBuffer)]).toEqual([0, 1, 2, 3])
  })

  it('a prompt the person cancels returns the 403 as it was', async () => {
    cancel = true
    const { error, response } = await patchWorkspace()
    expect(response.status).toBe(403)
    expect((error as { code?: string }).code).toBe('step_up.required')
    expect(sent.map((s) => s.path)).toEqual(['/workspaces/me'])
  })

  it('a refusal without options (no passkey) returns the 403 without a prompt', async () => {
    options = null
    const { error, response } = await patchWorkspace()
    expect(response.status).toBe(403)
    expect((error as { code?: string }).code).toBe('step_up.required')
    expect(credentialsGet).not.toHaveBeenCalled()
    expect(sent).toHaveLength(1)
  })

  it('asks at most once: a resend refused again comes back as it is', async () => {
    refuseResend = true
    const { error, response } = await patchWorkspace()
    expect(response.status).toBe(403)
    expect((error as { code?: string }).code).toBe('step_up.required')
    expect(credentialsGet).toHaveBeenCalledTimes(1)
    expect(sent.map((s) => s.method)).toEqual(['PATCH', 'POST', 'PATCH'])
  })

  it('an approval the server refuses comes back as that refusal', async () => {
    refuseApproval = true
    const { error, response } = await patchWorkspace()
    expect(response.status).toBe(403)
    expect((error as { code?: string }).code).toBe('step_up.spent')
    expect(sent.map((s) => s.method)).toEqual(['PATCH', 'POST'])
  })

  it('a refusal that is not a step-up is not touched', async () => {
    fetchMock.mockImplementation(async () => json({ code: 'workspace.forbidden', detail: 'No.' }, 403))
    const { error } = await patchWorkspace()
    expect((error as { code?: string }).code).toBe('workspace.forbidden')
    expect(credentialsGet).not.toHaveBeenCalled()
    expect(fetchMock).toHaveBeenCalledTimes(1)
  })

  it('after a token refresh, the resend still carries the original body', async () => {
    let refreshed = false
    setSession({ token: 'old', workspaceId: WS, refreshToken: 'r' })
    fetchMock.mockImplementation(async (input: unknown, init?: unknown) => {
      const req = input instanceof Request ? input : new Request(String(input), init as RequestInit)
      const path = new URL(req.url, 'http://t').pathname.replace(/^\/api/, '')
      if (path === '/auth/refresh') {
        refreshed = true
        return json({ token: 'new', refresh_token: 'r2' })
      }
      sent.push({
        method: req.method,
        path,
        headers: new Headers(req.headers),
        body: await req.text(),
        contentType: '',
      })
      if (req.headers.get('authorization') === 'Bearer old') return json({ code: 'auth' }, 401)
      if (path.endsWith('/approve')) return new Response(null, { status: 204 })
      if (req.headers.get('x-mycelium-step-up') === SID) return json({ ok: true })
      return required()
    })
    const { data } = await patchWorkspace()
    expect(refreshed).toBe(true)
    expect(data).toEqual({ ok: true })
    const bodies = sent.filter((s) => s.method === 'PATCH').map((s) => s.body)
    expect(bodies).toHaveLength(3)
    expect(new Set(bodies).size).toBe(1)
    expect(bodies[0]).toContain('Renamed')
  })
})

describe('authFetch and a reserved write', () => {
  it('sends the same form again, with the same authority, naming the approval', async () => {
    const form = new FormData()
    form.append('title', 'Minutes')
    // Text fields only: under jsdom a Blob is jsdom's, which Node's own
    // FormData serializes as "undefined", so a file part would test the
    // environment rather than the client.
    form.append('kind', 'meeting')
    const res = await authFetch('/notes/import', { method: 'POST', body: form })
    expect(res.status).toBe(200)
    expect(sent.map((s) => `${s.method} ${s.path}`)).toEqual([
      'POST /notes/import',
      `POST /step-up/${SID}/approve`,
      'POST /notes/import',
    ])
    const [first, , again] = sent
    for (const h of AUTHORITY) expect(again.headers.get(h)).toBe(first.headers.get(h))
    expect(again.headers.get('x-mycelium-step-up')).toBe(SID)
    // Same fields, whatever the boundary: the server reads forms field by field.
    for (const part of ['name="title"', 'Minutes', 'name="kind"', 'meeting']) {
      expect(first.body).toContain(part)
      expect(again.body).toContain(part)
    }
  })

  it('sends a JSON string again byte for byte', async () => {
    const body = JSON.stringify({ tokens: 1000, task_id: 'x' })
    const res = await authFetch('/tasks/budget', {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body,
    })
    expect(res.status).toBe(200)
    expect(sent[2].body).toBe(body)
    expect(sent[2].headers.get('x-mycelium-step-up')).toBe(SID)
  })

  it('a cancelled prompt returns the 403, and nothing is approved', async () => {
    cancel = true
    const res = await authFetch('/tasks/budget', { method: 'POST', body: '{}' })
    expect(res.status).toBe(403)
    expect(((await res.json()) as { code: string }).code).toBe('step_up.required')
    expect(sent).toHaveLength(1)
  })

  it('asks at most once', async () => {
    refuseResend = true
    const res = await authFetch('/tasks/budget', { method: 'POST', body: '{}' })
    expect(res.status).toBe(403)
    expect(credentialsGet).toHaveBeenCalledTimes(1)
    expect(sent).toHaveLength(3)
  })
})
