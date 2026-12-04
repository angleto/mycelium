// Settings -> Connections -> Inbound connectors: the two tag lists
// (docs/adr/0092).
//
// Pinned: removing a tag from a connector's list sends the whole remaining
// list with the version the connector was read at, so a concurrent edit is
// refused by the server instead of overwritten, and the other list is not
// sent at all (an absent list is left alone, an empty one is cleared).

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import i18n from '../i18n'

const connector = {
  id: 'c-1',
  name: 'Plaud',
  source: 'zapier',
  accepted_kinds: ['note'],
  default_project_tag_id: null,
  default_tag_ids: ['t-plaud', 't-voice'],
  unplaced_tag_ids: ['t-inbox'],
  acting_user_id: 'u-1',
  prefix: 'mycelium_ck_abcd',
  created_at: '2026-12-04T10:00:00Z',
  expires_at: '2027-12-04T10:00:00Z',
  last_used_at: null,
  previous_key_expires_at: null,
  rotated_at: null,
  revoked_at: null,
  version: 7,
}

const generic = [
  { id: 't-inbox', name: 'inbox', kind: 'generic' },
  { id: 't-plaud', name: 'plaud', kind: 'generic' },
  { id: 't-voice', name: 'voice', kind: 'generic' },
]

const GET = vi.fn((path: string, opts?: { params?: { query?: { kind?: string } } }) => {
  if (path === '/ingest-connectors') return Promise.resolve({ data: [connector] })
  if (path === '/tags') {
    const kind = opts?.params?.query?.kind
    return Promise.resolve({ data: kind === 'generic' ? generic : [] })
  }
  return Promise.resolve({ data: [] })
})
const PATCH = vi.fn(() => Promise.resolve({ data: connector }))

vi.mock('../api/client', async (orig) => {
  const real = await orig<typeof import('../api/client')>()
  return {
    ...real,
    api: { ...real.api, GET, PATCH },
    workspaceHeader: () => ({ 'X-Workspace-Id': 'ws-1' }),
  }
})

const { IngestConnectors } = await import('./IngestConnectors')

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
})

async function settle() {
  for (let i = 0; i < 4; i++) {
    await act(async () => {
      await Promise.resolve()
    })
  }
}

describe('IngestConnectors tag lists', () => {
  it('removing a tag sends the rest of that list with the read version', async () => {
    await act(async () => {
      root.render(<IngestConnectors />)
    })
    await settle()
    // The lists are read-only until the person asks to edit them.
    expect(host.querySelector('button.chip--rm')).toBeNull()
    const edit = [...host.querySelectorAll<HTMLButtonElement>('button')].find(
      (b) => b.textContent === i18n.t('ingestConnectors.editTags'),
    )
    expect(edit).toBeDefined()
    await act(async () => {
      edit!.click()
    })
    const chip = [...host.querySelectorAll<HTMLButtonElement>('button.chip--rm')].find((b) =>
      b.textContent?.startsWith('voice'),
    )
    expect(chip).toBeDefined()
    await act(async () => {
      chip!.click()
    })
    await settle()
    expect(PATCH).toHaveBeenCalledTimes(1)
    const [path, opts] = PATCH.mock.calls[0] as unknown as [
      string,
      { params: { path: { connector_id: string } }; body: Record<string, unknown> },
    ]
    expect(path).toBe('/ingest-connectors/{connector_id}')
    expect(opts.params.path.connector_id).toBe('c-1')
    expect(opts.body).toEqual({ expected_version: 7, default_tag_ids: ['t-plaud'] })
  })
})
