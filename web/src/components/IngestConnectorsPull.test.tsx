// Settings -> Connections -> Inbound connectors: a pull connector
// (docs/adr/0097).
//
// Pinned: a pull connector's row shows its last sync and offers "Sync now"
// instead of a key to rotate; pressing it asks the server and says the sync
// was requested. Creating one sends the person's active source, the adapter
// and the interval to the pull route, never to the keyed one. A live push
// connector of the person's can be chosen as the one it replaces, and the row
// then says to revoke it.

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { MemoryRouter } from 'react-router-dom'
import i18n from '../i18n'

const pull = {
  id: 'c-pull',
  name: 'Recorder',
  source: 'plaud',
  mode: 'pull',
  accepted_kinds: ['note'],
  default_project_tag_id: null,
  default_tag_ids: [],
  unplaced_tag_ids: [],
  acting_user_id: 'u-1',
  prefix: null,
  created_at: '2026-12-04T10:00:00Z',
  expires_at: null,
  last_used_at: null,
  previous_key_expires_at: null,
  rotated_at: null,
  revoked_at: null,
  version: 3,
  adapter: 'plaud',
  mcp_connection_id: 'm-1',
  sync_interval: 'hourly',
  type_from_speakers: true,
  next_sync_at: '2026-12-05T11:00:00Z',
  sync_running: false,
  sync_started_at: null,
  sync_requested_at: null,
  last_sync_at: '2026-12-05T10:00:00Z',
  last_sync_outcome: 'partial',
  last_sync_error: 'get_file failed: Internal error',
  last_sync_counts: { created: 2, updated: 1, unchanged: 4, failed: 1 },
}

const zap = {
  ...pull,
  id: 'c-zap',
  name: 'Plaud via Zapier',
  source: 'zapier',
  mode: 'push',
  prefix: 'myc_ingest_abc',
  adapter: null,
  mcp_connection_id: null,
  sync_interval: null,
  last_sync_at: null,
  last_sync_outcome: null,
  last_sync_error: null,
  last_sync_counts: null,
}
const revokedZap = { ...zap, id: 'c-old', name: 'Old zap', revoked_at: '2026-11-01T00:00:00Z' }

let rows: Record<string, unknown>[] = [pull]

const GET = vi.fn((path: string) => {
  if (path === '/ingest-connectors') return Promise.resolve({ data: rows })
  if (path === '/mcp-connections')
    return Promise.resolve({
      data: [
        { id: 'm-old', name: 'Gone', status: 'revoked' },
        { id: 'm-1', name: 'My recorder', status: 'active' },
      ],
    })
  if (path === '/source-adapters') return Promise.resolve({ data: [{ name: 'plaud', label: 'Plaud' }] })
  return Promise.resolve({ data: [] })
})
const POST = vi.fn((path: string) =>
  Promise.resolve({ data: path.endsWith('/sync') ? { state: 'queued', since: null } : pull }),
)

const DELETE = vi.fn(() => Promise.resolve({ data: undefined }))
const PATCH = vi.fn(() => Promise.resolve({ data: pull }))

vi.mock('../api/client', async (orig) => {
  const real = await orig<typeof import('../api/client')>()
  return {
    ...real,
    api: { ...real.api, GET, POST, DELETE, PATCH },
    workspaceHeader: () => ({ 'X-Workspace-Id': 'ws-1' }),
  }
})

const { IngestConnectors } = await import('./IngestConnectors')

let host: HTMLDivElement
let root: Root

beforeEach(async () => {
  rows = [pull]
  await i18n.changeLanguage('en')
  host = document.createElement('div')
  document.body.appendChild(host)
  root = createRoot(host)
})

afterEach(() => {
  act(() => root.unmount())
  host.remove()
  vi.clearAllMocks()
})

async function settle() {
  for (let i = 0; i < 4; i++) {
    await act(async () => {
      await Promise.resolve()
    })
  }
}

function button(label: string): HTMLButtonElement | undefined {
  return [...host.querySelectorAll<HTMLButtonElement>('button')].find(
    (b) => b.textContent === label,
  )
}

describe('IngestConnectors pull connector', () => {
  it('shows the interval and the categorisation without pressing Edit', async () => {
    // Seen on 2.5.18: both settings were drawn only after "Edit", and the
    // person could not find the switch.
    rows = [{ ...pull, type_from_speakers: false }]
    await act(async () => {
      root.render(<IngestConnectors />)
    })
    await settle()
    const text = host.querySelector('.ingest__item')!.textContent ?? ''
    expect(text).toContain(
      `${i18n.t('ingestConnectors.pull.categorisation')}:${i18n.t('ingestConnectors.pull.off')}`,
    )
    expect(text).toContain(
      `${i18n.t('ingestConnectors.pull.interval')}:${i18n.t('ingestConnectors.pull.intervals.hourly')}`,
    )
    expect(host.querySelector('.ingest__item input[type=checkbox]')).toBeNull()
  })

  it('lists the delivered notes a takeover left, each a link to its note', async () => {
    rows = [
      {
        ...pull,
        takes_over_connector_id: 'c-old',
        takeover: {
          adopted: 3,
          not_adopted: 1,
          leftovers: [{ note_id: 'n-9', title: 'Old call', external_ref: 'plaud:1700000000' }],
        },
      },
    ]
    await act(async () => {
      root.render(
        <MemoryRouter>
          <IngestConnectors />
        </MemoryRouter>,
      )
    })
    await settle()
    const link = host.querySelector<HTMLAnchorElement>('.ingest__leftovers a')!
    expect(link.textContent).toBe('Old call')
    expect(link.getAttribute('href')).toBe('/notes/n-9')
  })

  it('turns automatic categorisation off for a pull connector', async () => {
    await act(async () => {
      root.render(<IngestConnectors />)
    })
    await settle()
    await act(async () => {
      button(i18n.t('ingestConnectors.edit'))!.click()
    })
    const box = [...host.querySelectorAll<HTMLInputElement>('.ingest__item input[type=checkbox]')][0]!
    expect(box.checked).toBe(true)
    await act(async () => {
      box.click()
    })
    await settle()
    expect(PATCH).toHaveBeenCalledWith('/ingest-connectors/{connector_id}', {
      params: { header: { 'X-Workspace-Id': 'ws-1' }, path: { connector_id: 'c-pull' } },
      body: { expected_version: 3, type_from_speakers: false },
    })
  })

  it('edits how often a pull connector reads on its own, with the new presets', async () => {
    await act(async () => {
      root.render(<IngestConnectors />)
    })
    await settle()
    await act(async () => {
      button(i18n.t('ingestConnectors.edit'))!.click()
    })
    const select = [...host.querySelectorAll<HTMLSelectElement>('.ingest__item select')][0]!
    expect([...select.options].map((o) => o.value)).toEqual([
      '15m',
      '30m',
      'hourly',
      '3h',
      '6h',
      '12h',
      'daily',
      'manual',
    ])
    await act(async () => {
      select.value = '15m'
      select.dispatchEvent(new Event('change', { bubbles: true }))
    })
    await settle()
    expect(PATCH).toHaveBeenCalledWith('/ingest-connectors/{connector_id}', {
      params: { header: { 'X-Workspace-Id': 'ws-1' }, path: { connector_id: 'c-pull' } },
      body: { expected_version: 3, sync_interval: '15m' },
    })
  })

  it('shows the last sync and asks for a sync now', async () => {
    await act(async () => {
      root.render(<IngestConnectors />)
    })
    await settle()
    const text = host.textContent ?? ''
    expect(text).toContain(i18n.t('ingestConnectors.pull.outcome.partial'))
    expect(text).toContain('2 new, 1 updated, 4 unchanged, 1 not read')
    expect(text).toContain('get_file failed')
    expect(button(i18n.t('ingestConnectors.rotate'))).toBeUndefined()

    await act(async () => {
      button(i18n.t('ingestConnectors.pull.syncNow'))!.click()
    })
    await settle()
    expect(POST.mock.calls[0]?.[0]).toBe('/ingest-connectors/{connector_id}/sync')
    expect(host.textContent).toContain(i18n.t('ingestConnectors.pull.queued'))
  })

  it('follows an asked sync until the server says it ran', async () => {
    // Seen on production: the row kept "sync requested" after the worker had
    // run three times, because only a reload re-read the connector. Seen
    // failing here before the follow-up existed: the text never changed.
    vi.useFakeTimers()
    try {
      rows = [{ ...pull, last_sync_at: null, last_sync_outcome: null, last_sync_error: null }]
      await act(async () => {
        root.render(<IngestConnectors />)
      })
      await settle()
      await act(async () => {
        button(i18n.t('ingestConnectors.pull.syncNow'))!.click()
      })
      await settle()
      expect(host.textContent).toContain(i18n.t('ingestConnectors.pull.queued'))

      // The worker has not run yet: the server says requested, the row too.
      rows = [{ ...rows[0], sync_requested_at: '2026-12-05T10:00:00Z' }]
      await act(async () => {
        await vi.advanceTimersByTimeAsync(3000)
      })
      await settle()
      expect(host.textContent).toContain(i18n.t('ingestConnectors.pull.queued'))

      // It ran: the next read replaces the flag with the outcome.
      rows = [{ ...pull, sync_requested_at: null, last_sync_outcome: 'ok', last_sync_error: null }]
      await act(async () => {
        await vi.advanceTimersByTimeAsync(3000)
      })
      await settle()
      const text = host.textContent ?? ''
      expect(text).not.toContain(i18n.t('ingestConnectors.pull.queued'))
      expect(text).toContain(i18n.t('ingestConnectors.pull.outcome.ok'))

      // Nothing pending: no more reads.
      const reads = GET.mock.calls.filter(([p]) => p === '/ingest-connectors').length
      await act(async () => {
        await vi.advanceTimersByTimeAsync(30000)
      })
      expect(GET.mock.calls.filter(([p]) => p === '/ingest-connectors').length).toBe(reads)
    } finally {
      vi.useRealTimers()
    }
  })

  it('creates one on the active source through the pull route', async () => {
    await act(async () => {
      root.render(<IngestConnectors />)
    })
    await settle()
    await act(async () => {
      button(i18n.t('ingestConnectors.create'))!.click()
    })
    const radios = host.querySelectorAll<HTMLInputElement>('input[name="ingest-mode"]')
    await act(async () => {
      radios[1].click()
    })
    const options = [...host.querySelectorAll('option')].map((o) => o.textContent)
    expect(options).toContain('My recorder')
    expect(options).not.toContain('Gone')

    const name = host.querySelector<HTMLInputElement>('form input:not([type])')!
    await act(async () => {
      const set = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!
      set.call(name, 'Recorder')
      name.dispatchEvent(new Event('input', { bubbles: true }))
    })
    await act(async () => {
      button(i18n.t('ingestConnectors.confirmCreate'))!.click()
    })
    await settle()
    const [path, opts] = POST.mock.calls[0] as unknown as [string, { body: Record<string, unknown> }]
    expect(path).toBe('/ingest-connectors/pull')
    expect(opts.body).toMatchObject({
      name: 'Recorder',
      adapter: 'plaud',
      mcp_connection_id: 'm-1',
      sync_interval: 'hourly',
      type_from_speakers: true,
    })
  })

  it('replaces a live zap connector and says to revoke it', async () => {
    rows = [zap, revokedZap]
    await act(async () => {
      root.render(<IngestConnectors />)
    })
    await settle()
    await act(async () => {
      button(i18n.t('ingestConnectors.create'))!.click()
    })
    const radios = host.querySelectorAll<HTMLInputElement>('input[name="ingest-mode"]')
    await act(async () => {
      radios[1].click()
    })
    const replaces = [...host.querySelectorAll('select')].find((x) =>
      [...x.options].some((o) => o.value === 'c-zap'),
    )!
    expect([...replaces.options].map((o) => o.value)).toEqual(['', 'c-zap'])
    await act(async () => {
      replaces.value = 'c-zap'
      replaces.dispatchEvent(new Event('change', { bubbles: true }))
    })
    const name = host.querySelector<HTMLInputElement>('form input:not([type])')!
    await act(async () => {
      const set = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!
      set.call(name, 'Recorder')
      name.dispatchEvent(new Event('input', { bubbles: true }))
    })
    rows = [
      zap,
      {
        ...pull,
        takes_over_connector_id: 'c-zap',
        // A later run bound nothing: the row still says where the takeover
        // stands, which the server counts from the items on every read.
        last_sync_counts: { created: 0, updated: 0, unchanged: 6, failed: 0, adopted: 0 },
        takeover: { adopted: 5, not_adopted: 1 },
      },
    ]
    await act(async () => {
      button(i18n.t('ingestConnectors.confirmCreate'))!.click()
    })
    await settle()
    const [path, opts] = POST.mock.calls[0] as unknown as [string, { body: Record<string, unknown> }]
    expect(path).toBe('/ingest-connectors/pull')
    expect(opts.body).toMatchObject({ takes_over_connector_id: 'c-zap' })

    const text = host.textContent ?? ''
    expect(text).toContain(
      i18n.t('ingestConnectors.pull.revokeReplaced', { name: 'Plaud via Zapier' }),
    )
    expect(text).toContain(i18n.t('ingestConnectors.pull.adopted', { adopted: 5 }))
    expect(text).toContain(i18n.t('ingestConnectors.pull.notAdopted', { count: 1 }))
  })

  it('deletes a revoked connector, and says what ends when a pull connector replaces it', async () => {
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(true)
    try {
      rows = [
        revokedZap,
        { ...pull, takes_over_connector_id: 'c-old', takeover: { adopted: 3, not_adopted: 2 } },
      ]
      await act(async () => {
        root.render(<IngestConnectors />)
      })
      await settle()
      // A live connector offers no Delete: revoking comes first.
      const deletes = [...host.querySelectorAll<HTMLButtonElement>('button')].filter(
        (b) => b.textContent === i18n.t('ingestConnectors.delete'),
      )
      expect(deletes).toHaveLength(1)
      await act(async () => {
        deletes[0].click()
      })
      await settle()
      expect(confirm).toHaveBeenCalledWith(
        i18n.t('ingestConnectors.deleteEndsTakeover', { pull: 'Recorder', count: 2 }),
      )
      expect(DELETE).toHaveBeenCalledWith('/ingest-connectors/{connector_id}', {
        params: { header: { 'X-Workspace-Id': 'ws-1' }, path: { connector_id: 'c-old' } },
      })
    } finally {
      confirm.mockRestore()
    }
  })
})
