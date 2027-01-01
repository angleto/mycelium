import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { MemoryRouter } from 'react-router-dom'
import { SettingsMethodsRoute } from './SettingsMethodsRoute'
import { setSession } from '../auth/session'
import i18n from '../i18n'

// What the page of a person's methods promises, against a double of the API
// at the transport:
// - an approval names what was on the screen: the digest of the release and
//   the activation it was compared with, and only once the list was read whole;
// - the declared examples of a secret are said with their number, the new ones
//   marked, and beside them what the check does not see;
// - a release that holds nothing any more says why, and offers no reading;
// - a request of another kind of device is no request here.

const fetchMock = vi.hoisted(() => {
  const fn = vi.fn<(...args: unknown[]) => Promise<Response>>()
  globalThis.fetch = fn as unknown as typeof globalThis.fetch
  return fn
})

const ACTIVATION = '00000000-0000-4000-8000-0000000000a1'
const NOTE = '00000000-0000-4000-8000-0000000000b1'

type Row = Record<string, unknown> & { id: string }
const release = (n: number, more: Record<string, unknown> = {}): Row => ({
  id: `00000000-0000-4000-8000-00000000000${n}`,
  project_id: '00000000-0000-4000-8000-0000000000c1',
  version: `1.${n}.0`,
  commit: 'a'.repeat(40),
  manifest_sha256: String(n).repeat(64),
  files: 2,
  bytes: 10,
  created_at: '2026-12-25T10:00:00Z',
  emptied_at: null,
  emptied_why: null,
  ...more,
})
const NOW = release(1)
const NEXT = release(2)

let server: { active: Row | null; why_none: string | null; releases: Row[]; client: string }
const writes: { path: string; body: unknown }[] = []

function json(body: unknown, status = 200): Promise<Response> {
  return Promise.resolve(
    new Response(JSON.stringify(body), {
      status,
      headers: { 'content-type': 'application/json' },
    }),
  )
}

const file = (path: string, more: Record<string, unknown> = {}) => ({
  path,
  change: 'changed',
  executable: false,
  size: 3,
  note_id: null,
  parts: [],
  ...more,
})

function diff(cursor: string | null) {
  return {
    release: NEXT,
    against: NOW,
    activation_id: ACTIVATION,
    files_changed: 2,
    executables_changed: 1,
    secret_examples: 2,
    secret_examples_new: 1,
    findings: cursor
      ? []
      : [
          { path: 'a.md', new: true, line: 7, kind: 'named_value', text: 'token = [value]' },
          { path: 'b.md', new: false, line: null, kind: null, text: null },
        ],
    files: cursor
      ? [file('RULES.md', { note_id: NOTE, parts: [{ id: NOTE, change: 'changed' }] })]
      : [file('run.sh', { change: 'added', executable: true })],
    next_cursor: cursor ? null : 'more',
    truncated: !cursor,
  }
}

async function answer(...args: unknown[]): Promise<Response> {
  const request =
    args[0] instanceof Request
      ? args[0]
      : new Request(new URL(String(args[0]), 'http://t'), args[1] as RequestInit)
  const url = new URL(request.url, 'http://t')
  const path = url.pathname.replace(/^\/api/, '')
  if (request.method === 'POST') {
    const body = await request.text()
    writes.push({ path, body: body ? JSON.parse(body) : null })
    return path === '/methods/activate' ? json({ id: ACTIVATION }) : json({})
  }
  if (path === '/methods/active')
    return json({
      release: server.active,
      activation_id: server.active ? ACTIVATION : null,
      since: '2026-12-25T10:00:00Z',
      why_none: server.why_none,
    })
  if (path === '/methods/releases')
    return json({ items: server.releases, next_cursor: null, truncated: false })
  if (path === `/methods/releases/${NEXT.id}/diff`) return json(diff(url.searchParams.get('cursor')))
  if (path === '/methods/machines') return json({ machines: [] })
  if (path === '/methods/source')
    return json({
      project_id: null,
      project_name: null,
      notes_changed: 0,
      personal_workspace: false,
      notes: [],
    })
  if (path === '/methods/budget')
    return json({
      startup_ceiling_chars: 16000,
      event_ceiling_chars: 24000,
      server_startup_chars: 0,
      user_startup_override: null,
      active_release_exceeds_ceiling: false,
    })
  if (path === '/methods/agent-setup')
    return json({
      host: 'claude_code',
      server_version: '2.9.0',
      kit_version: '2.9.0',
      digest_status: 'verified',
      install_commands: [],
    })
  if (path === '/projects') return json([])
  if (path === '/auth/device/pending')
    return json({
      user_code: 'ABCD-EFGH',
      client: server.client,
      opened_at: '2026-12-25T10:00:00Z',
      expires_at: '2026-12-25T10:10:00Z',
      origin_ip: '192.0.2.7',
      scope: ['methods:read'],
    })
  return json({}, 404)
}

let host: HTMLDivElement
let root: Root

const settle = async () => {
  for (let i = 0; i < 10; i++) await act(async () => new Promise((r) => setTimeout(r, 0)))
}
const text = () => host.textContent ?? ''
const button = (label: string) =>
  [...host.querySelectorAll('button')].find((b) => b.textContent === label)
const press = async (label: string) => {
  const found = button(label)
  if (!found) throw new Error(`no button ${label} in: ${text()}`)
  await act(async () => found.click())
  await settle()
}

async function open(at = '/settings/methods') {
  await act(async () => {
    root.render(
      <MemoryRouter initialEntries={[at]}>
        <SettingsMethodsRoute />
      </MemoryRouter>,
    )
  })
  await settle()
}

beforeEach(async () => {
  await i18n.changeLanguage('en')
  setSession({ token: 'person-jwt', workspaceId: 'ws-1' })
  server = { active: NOW, why_none: null, releases: [NEXT, NOW], client: 'methods_kit' }
  writes.length = 0
  fetchMock.mockImplementation(answer)
  vi.stubGlobal('fetch', fetchMock)
  host = document.createElement('div')
  document.body.appendChild(host)
  root = createRoot(host)
})

afterEach(() => {
  act(() => root.unmount())
  host.remove()
  vi.unstubAllGlobals()
})

describe('SettingsMethodsRoute', () => {
  it('approves the release it showed, once its list was read whole', async () => {
    await open()
    expect(text()).toContain('Release 1.1.0 is in use')
    const [row] = host.querySelectorAll<HTMLElement>('li')
    await act(async () => row.querySelector('button')?.click())
    await settle()
    expect(text()).toContain('Compared with release 1.1.0')
    expect(text()).toContain('2 files differ, of which 1 can be run')
    expect(button('Approve this release')?.disabled).toBe(true)
    await press('Show the rest')
    expect(text()).toContain('the note, 1 part differs')
    expect(text()).toContain('a.md:7')
    await press('Approve this release')
    expect(writes).toEqual([
      {
        path: '/methods/activate',
        body: {
          release_id: NEXT.id,
          manifest_sha256: NEXT.manifest_sha256,
          replaces: ACTIVATION,
        },
      },
    ])
  })

  it('says the declared examples of a secret, the new ones marked, and what it cannot see', async () => {
    await open()
    await act(async () => host.querySelector('li button')?.dispatchEvent(new MouseEvent('click', { bubbles: true })))
    await settle()
    expect(text()).toContain('Invented secrets declared as examples: 2, new ones: 1')
    const [fresh, known] = host.querySelectorAll('[aria-label="Declared examples"] li')
    expect(fresh.textContent).toBe('newa.md:7value given to a secret nametoken = [value]')
    expect(known.textContent).toBe('b.mddeclared, nothing recognised in it')
    expect(text()).toContain('A password written in the middle of a sentence')
  })

  it('says why a release holds nothing, and offers no reading of it', async () => {
    server = {
      ...server,
      active: null,
      why_none: 'stopped',
      releases: [
        release(1, { emptied_at: '2026-12-25T10:00:00Z', emptied_why: 'expired' }),
        release(2, { emptied_at: '2026-12-25T10:00:00Z', emptied_why: 'withdrawn' }),
      ],
    }
    await open()
    expect(text()).toContain('You stopped the last release')
    const [expired, withdrawn] = host.querySelectorAll('li')
    expect(expired.textContent).toContain('no longer kept')
    expect(withdrawn.textContent).toContain('has been erased')
    expect(host.querySelectorAll('li button')).toHaveLength(0)
  })

  it('lets a machine in by the code it shows, and no other kind of device', async () => {
    await open('/settings/methods?code=ABCD-EFGH')
    expect(text()).toContain('A machine asks to read your methods.')
    await press('Connect')
    expect(writes).toEqual([{ path: '/auth/device/approve', body: { user_code: 'ABCD-EFGH' } }])
  })

  it('shows the request of an extension as no request', async () => {
    server.client = 'extension'
    await open('/settings/methods?code=ABCD-EFGH')
    expect(text()).toContain('No request is waiting behind that code')
    expect(button('Connect')).toBeUndefined()
  })
})
