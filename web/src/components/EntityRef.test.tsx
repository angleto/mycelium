import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act, type ReactElement } from 'react'
import type { NavigateFunction } from 'react-router-dom'
import { createRoot, type Root } from 'react-dom/client'
import i18n from '../i18n'
import { _clearCacheForTest, _seedCacheForTest, RESOLVE_ID, type LookupMatch } from '../lib/prefixLookup'
import { resetPinsForTest } from '../api/pins'
import { useEntityLinks } from '../lib/useEntityLinks'
import { _resetPeekForTest, usePeekStack } from '../lib/peek'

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
    if (path === '/tasks') return { data: [] }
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
  const POST = vi.fn(async () => ({ data: {}, error: undefined }))
  return {
    ...real,
    api: { ...real.api, GET, POST },
    workspaceHeader: () => ({ 'x-workspace-id': 'ws' }),
  }
})

const { api } = await import('../api/client')

const { EntityRef } = await import('./EntityRef')

let host: HTMLDivElement
let root: Root

function task(over: Partial<LookupMatch> = {}): LookupMatch {
  return {
    kind: 'task',
    id: TASK_ID,
    title: 'Roadmap',
    state_name: 'todo',
    is_terminal: false,
    is_archived: false,
    is_deleted: false,
    route_url: `/tasks/${TASK_ID}`,
    ...over,
  }
}

beforeEach(async () => {
  await i18n.changeLanguage('en')
  _clearCacheForTest()
  resetPinsForTest()
  vi.mocked(api.POST).mockClear()
  _seedCacheForTest('91cf6aaa', { prefix: '91cf6aaa', matches: [task()] }, RESOLVE_ID)
  host = document.createElement('div')
  document.body.append(host)
  root = createRoot(host)
})

afterEach(() => {
  act(() => root.unmount())
  host.remove()
  _clearCacheForTest()
})

async function render(el: ReactElement): Promise<HTMLDivElement> {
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

  it('is struck through when the task is closed, and grey when archived', async () => {
    _seedCacheForTest('aaaa0001', { prefix: 'aaaa0001', matches: [task({ is_terminal: true, state_name: 'done' })] }, RESOLVE_ID)
    _seedCacheForTest('aaaa0002', { prefix: 'aaaa0002', matches: [task({ is_archived: true })] }, RESOLVE_ID)
    await render(
      <>
        <EntityRef code="aaaa0001" written="@aaaa0001" />
        <EntityRef code="aaaa0002" written="@aaaa0002" />
      </>,
    )
    const [closed, archived] = Array.from(host.querySelectorAll('a.eref__chip'))
    expect(closed.classList.contains('chip--task-closed')).toBe(true)
    expect(closed.textContent).toContain('(done)')
    expect(archived.classList.contains('chip--archived')).toBe(true)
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

// The app's interceptor (AppShell mounts it) over the chip as drawn.
function Routed({ go, children }: { go: NavigateFunction; children: ReactElement }) {
  useEntityLinks(go)
  return children
}

describe('a click on the chip', () => {
  async function chip(go: NavigateFunction): Promise<HTMLAnchorElement> {
    await render(
      <Routed go={go}>
        <EntityRef code="91cf6aaa" written="@91cf6aaa" />
      </Routed>,
    )
    return host.querySelector('a.eref__chip') as HTMLAnchorElement
  }

  it('opens the entity in the app, in the same tab', async () => {
    const go = vi.fn()
    const a = await chip(go)
    const ev = new MouseEvent('click', { bubbles: true, cancelable: true, button: 0 })
    a.dispatchEvent(ev)
    expect(go).toHaveBeenCalledWith(`/tasks/${TASK_ID}`)
    expect(ev.defaultPrevented).toBe(true)
  })

  it.each([['metaKey'], ['ctrlKey'], ['shiftKey']])(
    'with %s is left to the browser, which opens the href in a new tab',
    async (mod) => {
      const go = vi.fn()
      const a = await chip(go)
      const ev = new MouseEvent('click', { bubbles: true, cancelable: true, button: 0, [mod]: true })
      a.dispatchEvent(ev)
      expect(go).not.toHaveBeenCalled()
      expect(ev.defaultPrevented).toBe(false)
      expect(a.getAttribute('href')).toBe(`/tasks/${TASK_ID}`)
    },
  )

  it('on a bar button does not navigate', async () => {
    const go = vi.fn()
    await chip(go)
    const copy = host.querySelector('button[aria-label="Copy the reference"]') as HTMLButtonElement
    copy.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true, button: 0 }))
    expect(go).not.toHaveBeenCalled()
  })
})

describe('the bar', () => {
  it('carries peek, open, pin and copy, reachable by keyboard after the chip', async () => {
    await render(<EntityRef code="91cf6aaa" written="@91cf6aaa" />)
    const bar = host.querySelector('[role="toolbar"]') as HTMLElement
    const controls = Array.from(bar.querySelectorAll('a, button'))
    expect(controls.map((b) => b.getAttribute('aria-label'))).toEqual([
      i18n.t('common.peek'),
      i18n.t('eref.open'),
      i18n.t('tasks.pin'),
      'Copy the reference',
    ])
    // The arrow is the same routed anchor as the chip.
    expect(controls[1].getAttribute('data-entity-route')).toBe(`/tasks/${TASK_ID}`)
    // Document order is tab order: chip, then the bar's controls. The bar is
    // shown by :focus-within, so focusing the chip is what opens it.
    const focusables = Array.from(host.querySelectorAll('a, button'))
    expect(focusables[0].classList.contains('eref__chip')).toBe(true)
    expect(controls.every((b) => (b as HTMLElement).tabIndex !== -1)).toBe(true)
  })

  it('pins the task it names', async () => {
    await render(<EntityRef code="91cf6aaa" written="@91cf6aaa" />)
    const pin = host.querySelector(`button[aria-label="${i18n.t('tasks.pin')}"]`) as HTMLButtonElement
    expect(pin.getAttribute('aria-pressed')).toBe('false')
    await act(async () => {
      pin.click()
    })
    expect(api.POST).toHaveBeenCalledWith(
      '/tasks/pin',
      expect.objectContaining({ body: { task_id: TASK_ID } }),
    )
    expect(pin.getAttribute('aria-pressed')).toBe('true')
  })

  it('copies the reference as ADR-0096 writes it, typed when it was written typed', async () => {
    const writeText = vi.fn(() => Promise.resolve())
    Object.defineProperty(navigator, 'clipboard', { value: { writeText }, configurable: true })
    _seedCacheForTest('91cf6aaa', { prefix: '91cf6aaa', matches: [task()] }, { ...RESOLVE_ID, kinds: ['task'] })
    await render(<EntityRef code="91cf6aaa" kind="task" written="@task:91cf6aaa" />)
    const copy = host.querySelector('button[aria-label="Copy the reference"]') as HTMLButtonElement
    await act(async () => {
      copy.click()
    })
    expect(writeText).toHaveBeenCalledWith('@task:91cf6aaa')
    expect(host.querySelector('[role="status"]')?.textContent).toBe('Copied')
  })

  it('the eye asks for the peek dialog the list rows open, with the title it knows', async () => {
    _resetPeekForTest()
    let seen: readonly { kind: string; id: string; title: string }[] = []
    function Probe() {
      seen = usePeekStack()
      return null
    }
    await render(
      <>
        <Probe />
        <EntityRef code="91cf6aaa" written="@91cf6aaa" />
      </>,
    )
    const eye = host.querySelector(`button[aria-label="${i18n.t('common.peek')}"]`) as HTMLButtonElement
    await act(async () => {
      eye.click()
    })
    expect(seen.map((e) => [e.kind, e.id, e.title])).toEqual([['task', TASK_ID, 'Roadmap']])
    // No second rendering of the task next to the chip.
    expect(document.body.querySelector('.eref-preview')).toBeNull()
    _resetPeekForTest()
  })
})

describe('in the editor', () => {
  it('the chip is no link: no href, nothing to navigate to, and the bar still opens it', async () => {
    await render(<EntityRef code="91cf6aaa" written="@91cf6aaa" editing />)
    const chipEl = host.querySelector('.eref__chip') as HTMLElement
    expect(chipEl.tagName).toBe('SPAN')
    expect(chipEl.hasAttribute('href')).toBe(false)
    expect(chipEl.hasAttribute('data-entity-route')).toBe(false)
    expect(chipEl.getAttribute('data-entity-prefix')).toBe('91cf6aaa')
    const open = host.querySelector('.eref__bar a') as HTMLAnchorElement
    expect(open.getAttribute('data-entity-route')).toBe(`/tasks/${TASK_ID}`)
  })

  it('a click on a reference inside an editor never navigates, the bar does', async () => {
    const go = vi.fn()
    function Links() {
      useEntityLinks(go)
      return null
    }
    host.innerHTML = ''
    const content = document.createElement('div')
    content.className = 'cm-content'
    content.innerHTML =
      '<span data-entity-prefix="91cf6aaa">@91cf6aaa</span>' +
      '<span class="eref__bar"><a data-entity-route="/tasks/x" href="/tasks/x">↗</a></span>'
    document.body.appendChild(content)
    const probe = document.createElement('div')
    document.body.appendChild(probe)
    const r = createRoot(probe)
    await act(async () => r.render(<Links />))
    const mark = content.querySelector('[data-entity-prefix]') as HTMLElement
    const ev = new MouseEvent('click', { bubbles: true, cancelable: true, button: 0 })
    mark.dispatchEvent(ev)
    expect(go).not.toHaveBeenCalled()
    expect(ev.defaultPrevented).toBe(false)
    ;(content.querySelector('.eref__bar a') as HTMLElement).dispatchEvent(
      new MouseEvent('click', { bubbles: true, cancelable: true, button: 0 }),
    )
    expect(go).toHaveBeenCalledWith('/tasks/x')
    act(() => r.unmount())
    probe.remove()
    content.remove()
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
