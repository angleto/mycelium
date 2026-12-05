// Settings -> Connections -> External sources (docs/adr/0095).
//
// Pinned: the callback's outcome is shown once and dropped from the address,
// a connection that needs a new consent offers "Connect again" (and an
// active one does not), its reason is shown in words, and Disconnect posts to
// the connection's own route after the person confirms. Only a disconnected
// connection offers Delete.

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { MemoryRouter, useLocation } from 'react-router-dom'
import i18n from '../i18n'

const base = {
  server_url: 'https://mcp.example.com/mcp',
  issuer: 'https://auth.example.com',
  scope: null,
  token_endpoint_auth_method: 'none',
  client_secret_expires_at: null,
  awaiting_consent: false,
  last_refreshed_at: null,
  created_at: '2026-12-04T10:00:00Z',
  version: 3,
}
const rows = [
  {
    ...base,
    id: 'c-1',
    name: 'Recorder',
    status: 'active',
    connected_at: '2026-12-04T10:00:00Z',
    last_error: null,
  },
  {
    ...base,
    id: 'c-2',
    name: 'Old one',
    status: 'reconsent_required',
    connected_at: null,
    last_error: 'invalid_grant',
  },
  {
    ...base,
    id: 'c-3',
    name: 'Gone',
    status: 'revoked',
    connected_at: null,
    last_error: null,
  },
]

const GET = vi.fn(() => Promise.resolve({ data: rows }))
const POST = vi.fn(() => Promise.resolve({ data: { ...rows[0], status: 'revoked' } }))
const DELETE = vi.fn(() => Promise.resolve({ data: undefined }))

vi.mock('../api/client', async (orig) => {
  const real = await orig<typeof import('../api/client')>()
  return {
    ...real,
    api: { ...real.api, GET, POST, DELETE },
    workspaceHeader: () => ({ 'X-Workspace-Id': 'ws-1' }),
  }
})

const { ExternalSources } = await import('./ExternalSources')

let host: HTMLDivElement
let root: Root

function Probe() {
  return <output data-testid="search">{useLocation().search}</output>
}

beforeEach(async () => {
  await i18n.changeLanguage('en')
  host = document.createElement('div')
  document.body.appendChild(host)
  root = createRoot(host)
})

afterEach(() => {
  act(() => root.unmount())
  host.remove()
  vi.clearAllMocks()
  vi.restoreAllMocks()
})

async function render(entry: string) {
  await act(async () => {
    root.render(
      <MemoryRouter initialEntries={[entry]}>
        <ExternalSources />
        <Probe />
      </MemoryRouter>,
    )
  })
  for (let i = 0; i < 4; i++) {
    await act(async () => {
      await Promise.resolve()
    })
  }
}

function buttons(label: string): HTMLButtonElement[] {
  return [...host.querySelectorAll<HTMLButtonElement>('button')].filter(
    (b) => b.textContent === label,
  )
}

describe('ExternalSources', () => {
  it('shows the callback outcome once and drops it from the address', async () => {
    await render('/settings/connections?mcp=connected&tab=x')
    expect(host.textContent).toContain(i18n.t('externalSources.outcome.connected'))
    expect(host.querySelector('output')?.textContent).toBe('?tab=x')
  })

  it('offers a new consent only where one is needed, with the reason in words', async () => {
    await render('/settings/connections')
    expect(buttons(i18n.t('externalSources.reconnect'))).toHaveLength(1)
    expect(host.textContent).toContain(i18n.t('externalSources.status.reconsent_required'))
    expect(host.textContent).toContain(i18n.t('externalSources.errors.invalid_grant'))
    expect(host.textContent).not.toContain('invalid_grant')
  })

  it('disconnects the connection it names after a confirmation', async () => {
    vi.spyOn(window, 'confirm').mockReturnValue(true)
    await render('/settings/connections')
    const [first] = buttons(i18n.t('externalSources.disconnect'))
    await act(async () => {
      first.click()
    })
    expect(POST).toHaveBeenCalledTimes(1)
    const [path, opts] = POST.mock.calls[0] as unknown as [
      string,
      { params: { path: { connection_id: string } } },
    ]
    expect(path).toBe('/mcp-connections/{connection_id}/disconnect')
    expect(opts.params.path.connection_id).toBe('c-1')
  })

  it('deletes only a disconnected connection, after a confirmation', async () => {
    vi.spyOn(window, 'confirm').mockReturnValue(true)
    await render('/settings/connections')
    const del = buttons(i18n.t('externalSources.delete'))
    expect(del).toHaveLength(1)
    await act(async () => {
      del[0]!.click()
    })
    expect(DELETE).toHaveBeenCalledWith('/mcp-connections/{connection_id}', {
      params: { header: { 'X-Workspace-Id': 'ws-1' }, path: { connection_id: 'c-3' } },
    })
  })
})
