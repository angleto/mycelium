import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import i18n from '../i18n'
import { _clearCacheForTest, _seedCacheForTest, RESOLVE_ID } from '../lib/prefixLookup'

// The one chip of a written reference (task dd291bc6): what it shows, what
// its bar does, and what it leaves alone. The network is the API client,
// answered here per path; the lookup cache is seeded as the editor's pump
// would have warmed it.

const TASK_ID = '91cf6aaa-0000-4000-8000-000000000001'
const TAG_ID = 'c0ffee12-0000-4000-8000-000000000002'

vi.mock('../api/client', async (orig) => {
  const real = await orig<typeof import('../api/client')>()
  const GET = vi.fn(async (path: string) => {
    if (path === '/tags') return { data: [{ id: TAG_ID, name: 'design', color: '#123456' }] }
    if (path === '/actors') {
      return {
        data: [
          { handle: 'angeloleto', kind: 'user', display_name: 'Angelo Leto', ref_id: 'u1' },
          { handle: 'claude-bot', kind: 'ai_assistant', display_name: 'Claude', ref_id: 'a1' },
        ],
      }
    }
    if (path === '/tasks/{task_id}') {
      return {
        data: {
          title: 'Roadmap',
          state: 'todo',
          description: '# Titolo\n\nPrimo **paragrafo** con un [link](https://x).\n\nSecondo.',
          tags: [{ id: 'p', kind: 'project', name: 'mycelium', color: null }],
        },
      }
    }
    return { data: null }
  })
  return { ...real, api: { ...real.api, GET }, workspaceHeader: () => ({ 'x-workspace-id': 'ws' }) }
})

const { EntityRef } = await import('./EntityRef')

let host: HTMLDivElement
let root: Root

beforeEach(async () => {
  await i18n.changeLanguage('en')
  _clearCacheForTest()
  _seedCacheForTest(
    '91cf6aaa',
    {
      prefix: '91cf6aaa',
      matches: [
        {
          kind: 'task',
          id: TASK_ID,
          title: 'Roadmap',
          state_name: 'todo',
          is_terminal: false,
          is_archived: false,
          is_deleted: false,
          route_url: `/tasks/${TASK_ID}`,
        },
      ],
    },
    RESOLVE_ID,
  )
  host = document.createElement('div')
  document.body.append(host)
  root = createRoot(host)
})

afterEach(() => {
  act(() => root.unmount())
  host.remove()
  _clearCacheForTest()
  vi.restoreAllMocks()
})

async function render(el: React.ReactElement): Promise<HTMLDivElement> {
  await act(async () => {
    root.render(el)
  })
  return host
}

describe('the chip', () => {
  it('is a plain anchor to the entity, routed by the interceptor, with the live title and state', async () => {
    await render(<EntityRef code="91cf6aaa" written="@91cf6aaa" />)
    const a = host.querySelector('a.eref__chip') as HTMLAnchorElement
    expect(a.getAttribute('href')).toBe(`/tasks/${TASK_ID}`)
    // The interceptor keys on this: an ordinary click navigates in the app,
    // a Cmd/Ctrl click is left to the browser, which opens the href.
    expect(a.getAttribute('data-entity-route')).toBe(`/tasks/${TASK_ID}`)
    expect(a.textContent).toContain('Roadmap')
    expect(a.textContent).toContain('(todo)')
  })

  it('a reference that names nothing stays the text written, marked broken', async () => {
    _seedCacheForTest('deadbeef', { prefix: 'deadbeef', matches: [] }, RESOLVE_ID)
    await render(<EntityRef code="deadbeef" written="@deadbeef" />)
    expect(host.querySelector('a')).toBeNull()
    expect(host.querySelector('.md-ref--unresolved')?.textContent).toBe('@deadbeef')
  })

  it('a backticked code that names nothing stays code', async () => {
    _seedCacheForTest('deadbeef', { prefix: 'deadbeef', matches: [] }, RESOLVE_ID)
    await render(<EntityRef code="deadbeef" written="deadbeef" fallback="code" />)
    expect(host.querySelector('code.md-prefix--unresolved')?.textContent).toBe('deadbeef')
  })
})

describe('the bar', () => {
  it('carries preview, pin and copy, reachable by keyboard after the chip', async () => {
    await render(<EntityRef code="91cf6aaa" written="@91cf6aaa" />)
    const bar = host.querySelector('[role="toolbar"]') as HTMLElement
    const buttons = Array.from(bar.querySelectorAll('button'))
    expect(buttons.map((b) => b.getAttribute('aria-label'))).toEqual([
      'Preview',
      i18n.t('tasks.pin'),
      'Copy the reference',
    ])
    // Document order is tab order: chip, then the bar's buttons. The bar is
    // shown by :focus-within, so focusing the chip is what opens it.
    const focusables = Array.from(host.querySelectorAll('a, button'))
    expect(focusables[0].tagName).toBe('A')
    expect(buttons.every((b) => !b.disabled && b.tabIndex !== -1)).toBe(true)
  })

  it('copies the reference as ADR-0096 writes it, typed when it was written typed', async () => {
    const writeText = vi.fn(() => Promise.resolve())
    Object.defineProperty(navigator, 'clipboard', { value: { writeText }, configurable: true })
    _seedCacheForTest(
      '91cf6aaa',
      { prefix: '91cf6aaa', matches: [] },
      { ...RESOLVE_ID, kinds: ['note'] },
    )
    _seedCacheForTest(
      '91cf6aaa',
      {
        prefix: '91cf6aaa',
        matches: [
          {
            kind: 'task',
            id: TASK_ID,
            title: 'Roadmap',
            state_name: 'todo',
            is_terminal: false,
            is_archived: false,
            is_deleted: false,
            route_url: `/tasks/${TASK_ID}`,
          },
        ],
      },
      { ...RESOLVE_ID, kinds: ['task'] },
    )
    await render(<EntityRef code="91cf6aaa" kind="task" written="@task:91cf6aaa" />)
    const copy = host.querySelector('button[aria-label="Copy the reference"]') as HTMLButtonElement
    await act(async () => {
      copy.click()
    })
    expect(writeText).toHaveBeenCalledWith('@task:91cf6aaa')
    expect(host.querySelector('[role="status"]')?.textContent).toBe('Copied')
  })

  it('the eye opens a preview in the same window, and Esc closes it', async () => {
    await render(<EntityRef code="91cf6aaa" written="@91cf6aaa" />)
    const eye = host.querySelector('button[aria-label="Preview"]') as HTMLButtonElement
    await act(async () => {
      eye.click()
    })
    const dialog = document.body.querySelector('.eref-preview') as HTMLElement
    expect(dialog).not.toBeNull()
    expect(eye.getAttribute('aria-expanded')).toBe('true')
    await vi.waitFor(() => expect(dialog.textContent).toContain('Primo paragrafo con un link.'))
    expect(dialog.textContent).toContain('Roadmap')
    expect(dialog.textContent).toContain('(todo)')
    expect(dialog.textContent).toContain('mycelium')
    // Its "open" is the same kind of routed anchor as the chip.
    expect(dialog.querySelector('a')?.getAttribute('data-entity-route')).toBe(`/tasks/${TASK_ID}`)
    await act(async () => {
      document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }))
    })
    expect(document.body.querySelector('.eref-preview')).toBeNull()
  })
})

describe('people and tags', () => {
  it('a handle names a person or an agent, with no route and no pin', async () => {
    await render(<EntityRef code="claude-bot" kind="user" written="@claude-bot" />)
    await vi.waitFor(() => expect(host.querySelector('.eref__chip--user')).not.toBeNull())
    const chip = host.querySelector('.eref__chip--user') as HTMLElement
    expect(chip.textContent).toContain('Claude')
    expect(chip.title).toContain('agent')
    expect(host.querySelector('a')).toBeNull()
    expect(host.querySelectorAll('[role="toolbar"] button')).toHaveLength(1)
  })

  it('an untyped @word that names nobody is ordinary text; a typed one is broken', async () => {
    await render(
      <>
        <EntityRef code="media" kind="user" written="@media" quiet />
        <EntityRef code="nobody" kind="user" written="@user:nobody" />
      </>,
    )
    await vi.waitFor(() => expect(host.querySelector('.md-ref--unresolved')).not.toBeNull())
    expect(host.querySelector('.md-ref--unresolved')?.textContent).toBe('@user:nobody')
    expect(host.textContent).toBe('@media@user:nobody')
  })

  it('a typed tag resolves by its code to the tag, routed to its notes', async () => {
    await render(<EntityRef code="c0ffee12" kind="tag" written="@tag:c0ffee12" />)
    await vi.waitFor(() => expect(host.querySelector('a.eref__chip--tag')).not.toBeNull())
    const a = host.querySelector('a.eref__chip--tag') as HTMLAnchorElement
    expect(a.textContent).toContain('design')
    expect(a.getAttribute('data-entity-route')).toBe(`/notes?tag=${TAG_ID}`)
  })
})
