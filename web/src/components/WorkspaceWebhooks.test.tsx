// Settings -> Connections -> Workspace webhooks (docs/adr/0090).
//
// Pinned: a list request that never gets an answer (the typed client rejects
// with "fetch failed") is shown as an error and ends the loading state,
// instead of leaving the card on "Loading" with an unhandled rejection.

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import i18n from '../i18n'

vi.mock('../api/client', async (orig) => {
  const real = await orig<typeof import('../api/client')>()
  return {
    ...real,
    api: { ...real.api, GET: vi.fn(() => Promise.reject(new TypeError('fetch failed'))) },
    workspaceHeader: () => ({ 'X-Workspace-Id': 'ws-1' }),
  }
})

const { WorkspaceWebhooks } = await import('./WorkspaceWebhooks')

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
})

describe('WorkspaceWebhooks', () => {
  it('shows a failed list request instead of loading forever', async () => {
    await act(async () => {
      root.render(<WorkspaceWebhooks />)
    })
    for (let i = 0; i < 3; i++) {
      await act(async () => {
        await Promise.resolve()
      })
    }
    const text = host.textContent ?? ''
    expect(host.querySelector('.err')?.textContent).toBe('fetch failed')
    expect(text).not.toContain(i18n.t('home.loading'))
    expect(text).toContain(i18n.t('workspaceWebhooks.title'))
  })
})
