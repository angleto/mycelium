// The left menu's "Sync <source>" under Notes (docs/adr/0097).
//
// Pinned: a button only for a pull connector that can read now (not revoked,
// its connection active), labelled with the adapter's name; pressing it asks
// the connector's own sync route, and the button says asked, then done once
// the server no longer shows the sync as requested.

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import i18n from '../i18n'

const pull = {
  id: 'c-pull',
  name: 'Recorder',
  mode: 'pull',
  adapter: 'plaud',
  mcp_connection_id: 'm-1',
  revoked_at: null,
  sync_running: false,
  sync_requested_at: null,
  last_sync_outcome: 'ok',
}
let connectors: Record<string, unknown>[] = []

const GET = vi.fn((path: string) => {
  if (path === '/ingest-connectors') return Promise.resolve({ data: connectors })
  if (path === '/mcp-connections')
    return Promise.resolve({
      data: [
        { id: 'm-1', status: 'active' },
        { id: 'm-gone', status: 'revoked' },
      ],
    })
  if (path === '/source-adapters') return Promise.resolve({ data: [{ name: 'plaud', label: 'Plaud' }] })
  return Promise.resolve({ data: [] })
})
const POST = vi.fn(() => Promise.resolve({ data: { state: 'queued', since: null } }))

vi.mock('../api/client', async (orig) => {
  const real = await orig<typeof import('../api/client')>()
  return {
    ...real,
    api: { ...real.api, GET, POST },
    workspaceHeader: () => ({ 'X-Workspace-Id': 'ws-1' }),
  }
})

const { SourceSyncNav } = await import('./SourceSyncNav')

let host: HTMLDivElement
let root: Root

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
  vi.useRealTimers()
})

async function settle() {
  for (let i = 0; i < 4; i++) {
    await act(async () => {
      await Promise.resolve()
    })
  }
}

describe('SourceSyncNav', () => {
  it('shows a button only for a pull connector that can read now', async () => {
    connectors = [
      pull,
      { ...pull, id: 'c-revoked', revoked_at: '2026-12-01T00:00:00Z' },
      { ...pull, id: 'c-disconnected', mcp_connection_id: 'm-gone' },
      { ...pull, id: 'c-push', mode: 'push', adapter: null, mcp_connection_id: null },
    ]
    await act(async () => {
      root.render(<SourceSyncNav />)
    })
    await settle()
    const labels = [...host.querySelectorAll('button')].map((b) => b.textContent)
    expect(labels).toEqual(['Sync Plaud'])
  })

  it('renders nothing without such a connector', async () => {
    connectors = [{ ...pull, revoked_at: '2026-12-01T00:00:00Z' }]
    await act(async () => {
      root.render(<SourceSyncNav />)
    })
    await settle()
    expect(host.querySelector('button')).toBeNull()
  })

  it('asks the sync, then says done once the server has run it', async () => {
    vi.useFakeTimers()
    connectors = [pull]
    await act(async () => {
      root.render(<SourceSyncNav />)
    })
    await settle()
    const button = host.querySelector('button')!
    await act(async () => {
      button.click()
    })
    await settle()
    expect(POST).toHaveBeenCalledWith('/ingest-connectors/{connector_id}/sync', {
      params: { header: { 'X-Workspace-Id': 'ws-1' }, path: { connector_id: 'c-pull' } },
    })
    expect(button.textContent).toContain(i18n.t('sourceSync.queued'))
    expect(button.disabled).toBe(true)

    // The worker has run it: nothing requested any more.
    connectors = [{ ...pull, last_sync_at: '2026-12-05T20:00:00Z' }]
    await act(async () => {
      vi.advanceTimersByTime(3000)
    })
    await settle()
    expect(host.querySelector('button')!.textContent).toContain(i18n.t('sourceSync.done'))
    expect(host.querySelector('button')!.disabled).toBe(false)
  })
})
