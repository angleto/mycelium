// The OAuth connections of one inbound connector (ADR-0091).
//
// Pinned: the active grants are listed with the client's name, the redirect
// target the approval sent tokens to, and when they were last used; Revoke
// asks first, then posts to the grant's revoke route and re-reads the list;
// revoked grants stay out of sight until the toggle shows them.

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import i18n from '../i18n'

type Grant = {
  id: string
  client_id: string
  client_name: string
  redirect_target: string
  approved_by_id: string | null
  approved_at: string
  last_used_at: string | null
  revoked_at: string | null
}

let grants: Grant[]
const posts: string[] = []

vi.mock('../api/client', async (orig) => {
  const real = await orig<typeof import('../api/client')>()
  return {
    ...real,
    api: {
      ...real.api,
      GET: vi.fn(async (path: string) => {
        if (path === '/ingest-connectors/{connector_id}/oauth-grants') return { data: grants }
        return { error: { detail: 'unexpected' } }
      }),
      POST: vi.fn(
        async (
          path: string,
          init: { params: { path: { connector_id: string; grant_id: string } } },
        ) => {
          const { connector_id, grant_id } = init.params.path
          posts.push(`${path}|${connector_id}|${grant_id}`)
          grants = grants.map((g) =>
            g.id === grant_id ? { ...g, revoked_at: '2026-12-04T10:00:00Z' } : g,
          )
          return { data: grants.find((g) => g.id === grant_id) }
        },
      ),
    },
    workspaceHeader: () => ({ 'x-workspace-id': 'ws-1' }),
  }
})

const { IngestOAuthGrants } = await import('./IngestOAuthGrants')

let host: HTMLDivElement
let root: Root

async function settle() {
  for (let i = 0; i < 5; i++) {
    await act(async () => {
      await Promise.resolve()
    })
  }
}

beforeEach(async () => {
  await i18n.changeLanguage('en')
  posts.length = 0
  grants = [
    {
      id: 'g-1',
      client_id: 'mycelium_cc_zap',
      client_name: 'Mycelium for Zapier',
      redirect_target: 'https://zapier.com',
      approved_by_id: 'u-me',
      approved_at: '2026-12-04T08:00:00Z',
      last_used_at: null,
      revoked_at: null,
    },
    {
      id: 'g-0',
      client_id: 'mycelium_cc_old',
      client_name: 'Old n8n',
      redirect_target: 'https://n8n.example',
      approved_by_id: 'u-me',
      approved_at: '2026-11-01T08:00:00Z',
      last_used_at: '2026-11-02T08:00:00Z',
      revoked_at: '2026-11-03T08:00:00Z',
    },
  ]
  host = document.createElement('div')
  document.body.appendChild(host)
  root = createRoot(host)
})

afterEach(() => {
  act(() => root.unmount())
  host.remove()
  vi.restoreAllMocks()
})

describe('IngestOAuthGrants', () => {
  it('lists active grants with client and target, and hides revoked ones behind a toggle', async () => {
    await act(async () => {
      root.render(<IngestOAuthGrants connectorId="c-1" />)
    })
    await settle()
    const text = host.textContent ?? ''
    expect(text).toContain('Mycelium for Zapier')
    expect(text).toContain('https://zapier.com')
    expect(text).toContain(i18n.t('ingestConnectors.grantNeverUsed'))
    expect(text).not.toContain('Old n8n')
    const toggle = host.querySelector('input[type="checkbox"]') as HTMLInputElement
    await act(async () => {
      toggle.click()
    })
    expect(host.textContent).toContain('Old n8n')
  })

  it('revokes a grant after confirming, through its own route', async () => {
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(true)
    await act(async () => {
      root.render(<IngestOAuthGrants connectorId="c-1" />)
    })
    await settle()
    const revoke = [...host.querySelectorAll('button')].find(
      (b) => b.textContent === i18n.t('ingestConnectors.grantRevoke'),
    ) as HTMLButtonElement
    await act(async () => {
      revoke.click()
    })
    await settle()
    expect(confirm).toHaveBeenCalledWith(
      i18n.t('ingestConnectors.grantRevokeConfirm', { client: 'Mycelium for Zapier' }),
    )
    expect(posts).toEqual([
      '/ingest-connectors/{connector_id}/oauth-grants/{grant_id}/revoke|c-1|g-1',
    ])
    expect(host.textContent).toContain(i18n.t('ingestConnectors.grantsEmpty'))
  })

  it('does nothing when the person cancels', async () => {
    vi.spyOn(window, 'confirm').mockReturnValue(false)
    await act(async () => {
      root.render(<IngestOAuthGrants connectorId="c-1" />)
    })
    await settle()
    const revoke = [...host.querySelectorAll('button')].find(
      (b) => b.textContent === i18n.t('ingestConnectors.grantRevoke'),
    ) as HTMLButtonElement
    await act(async () => {
      revoke.click()
    })
    await settle()
    expect(posts).toEqual([])
  })
})
