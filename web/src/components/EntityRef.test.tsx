import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act, type ReactElement } from 'react'
import type { NavigateFunction } from 'react-router-dom'
import { createRoot, type Root } from 'react-dom/client'
import i18n from '../i18n'
import { _clearCacheForTest, _seedCacheForTest, referenceLookup, type LookupMatch } from '../lib/prefixLookup'
import { resetPinsForTest } from '../api/pins'
import { useEntityLinks } from '../lib/useEntityLinks'
import { setOpener } from '../lib/open'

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
  _seedCacheForTest('91cf6aaa', { prefix: '91cf6aaa', matches: [task()] }, referenceLookup(null))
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
    _seedCacheForTest('aaaa0001', { prefix: 'aaaa0001', matches: [task({ is_terminal: true, state_name: 'done' })] }, referenceLookup(null))
    _seedCacheForTest('aaaa0002', { prefix: 'aaaa0002', matches: [task({ is_archived: true })] }, referenceLookup(null))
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

  it('to a memory shows its first line and leads to the page that shows it whole', async () => {
    const id = '7a3c91e0-0000-4000-8000-000000000001'
    const memory = {
      ...task({ id, title: 'Tests run on their own database' }),
      kind: 'memory' as const,
      state_name: null,
      is_terminal: null,
      route_url: `/memory?blob=${id}`,
    }
    _seedCacheForTest('7a3c91e0', { prefix: '7a3c91e0', matches: [memory] }, referenceLookup(null))
    await render(<EntityRef code="7a3c91e0" written="@7a3c91e0" />)
    const a = host.querySelector('a.eref__chip') as HTMLAnchorElement
    expect(a.getAttribute('data-entity-route')).toBe(`/memory?blob=${id}`)
    expect(a.title).toBe('memory: Tests run on their own database (@7a3c91e0)')
    // No dialog and no pin: those are of a task and a note.
    expect(host.querySelectorAll('.eref__bar button')).toHaveLength(1)
  })

  it('a reference that names nothing stays the text written, marked broken', async () => {
    _seedCacheForTest('deadbeef', { prefix: 'deadbeef', matches: [] }, referenceLookup(null))
    await render(<EntityRef code="deadbeef" written="@deadbeef" />)
    expect(host.querySelector('a')).toBeNull()
    expect(host.querySelector('.md-ref--unresolved')?.textContent).toBe('@deadbeef')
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

  it('opens the entity as a dialog over the page, not as a navigation', async () => {
    const go = vi.fn()
    const opened = vi.fn()
    setOpener(opened)
    const a = await chip(go)
    const ev = new MouseEvent('click', { bubbles: true, cancelable: true, button: 0 })
    a.dispatchEvent(ev)
    expect(opened).toHaveBeenCalledWith({ kind: 'task', id: TASK_ID })
    expect(go).not.toHaveBeenCalled()
    expect(ev.defaultPrevented).toBe(true)
    setOpener(null)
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
  it('carries the eye, pin and copy, reachable by keyboard after the chip', async () => {
    await render(<EntityRef code="91cf6aaa" written="@91cf6aaa" />)
    const bar = host.querySelector('[role="toolbar"]') as HTMLElement
    const controls = Array.from(bar.querySelectorAll('a, button'))
    expect(controls.map((b) => b.getAttribute('aria-label'))).toEqual([
      i18n.t('common.peek'),
      i18n.t('tasks.pin'),
      'Copy the reference',
    ])
    // Document order is tab order: chip, then the bar's controls. The bar
    // opens on focus inside the chip, so focusing the chip is what opens it.
    const focusables = Array.from(host.querySelectorAll('a, button'))
    expect(focusables[0].classList.contains('eref__chip')).toBe(true)
    expect(controls.every((b) => (b as HTMLElement).tabIndex !== -1)).toBe(true)
  })

  it('opens on focus inside the chip and closes when focus leaves it', async () => {
    await render(
      <>
        <EntityRef code="91cf6aaa" written="@91cf6aaa" />
        <button type="button" id="elsewhere">
          elsewhere
        </button>
      </>,
    )
    const bar = host.querySelector('[role="toolbar"]') as HTMLElement
    expect(bar.getAttribute('popover')).toBe('manual')
    expect(bar.classList.contains('eref__bar--open')).toBe(false)
    act(() => (host.querySelector('.eref__chip') as HTMLElement).focus())
    expect(bar.classList.contains('eref__bar--open')).toBe(true)
    act(() => (bar.querySelector('button') as HTMLElement).focus())
    expect(bar.classList.contains('eref__bar--open')).toBe(true)
    act(() => (host.querySelector('#elsewhere') as HTMLElement).focus())
    expect(bar.classList.contains('eref__bar--open')).toBe(false)
  })

  it('opens after a short hover and closes when the pointer leaves', async () => {
    vi.useFakeTimers()
    try {
      await render(<EntityRef code="91cf6aaa" written="@91cf6aaa" />)
      const root = host.querySelector('.eref') as HTMLElement
      const bar = host.querySelector('[role="toolbar"]') as HTMLElement
      act(() => {
        root.dispatchEvent(new PointerEvent('pointerover', { bubbles: true, pointerType: 'mouse' }))
      })
      expect(bar.classList.contains('eref__bar--open')).toBe(false)
      act(() => vi.advanceTimersByTime(400))
      expect(bar.classList.contains('eref__bar--open')).toBe(true)
      act(() => {
        root.dispatchEvent(new PointerEvent('pointerout', { bubbles: true, pointerType: 'mouse' }))
      })
      act(() => vi.advanceTimersByTime(200))
      expect(bar.classList.contains('eref__bar--open')).toBe(false)
    } finally {
      vi.useRealTimers()
    }
  })

  it('the eye closes the bar as it opens the dialog', async () => {
    const opened: unknown[] = []
    setOpener((t) => opened.push(t))
    await render(<EntityRef code="91cf6aaa" written="@91cf6aaa" />)
    const bar = host.querySelector('[role="toolbar"]') as HTMLElement
    const eye = bar.querySelector(`button[aria-label="${i18n.t('common.peek')}"]`) as HTMLButtonElement
    act(() => eye.focus())
    expect(bar.classList.contains('eref__bar--open')).toBe(true)
    act(() => eye.click())
    expect(opened).toEqual([{ kind: 'task', id: TASK_ID }])
    expect(bar.classList.contains('eref__bar--open')).toBe(false)
    setOpener(null)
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
    _seedCacheForTest('91cf6aaa', { prefix: '91cf6aaa', matches: [task()] }, referenceLookup('task'))
    await render(<EntityRef code="91cf6aaa" kind="task" written="@task:91cf6aaa" />)
    const copy = host.querySelector('button[aria-label="Copy the reference"]') as HTMLButtonElement
    await act(async () => {
      copy.click()
    })
    expect(writeText).toHaveBeenCalledWith('@task:91cf6aaa')
    expect(host.querySelector('[role="status"]')?.textContent).toBe('Copied')
  })

  it('the eye opens the dialog every task and note opens in', async () => {
    const opened = vi.fn()
    setOpener(opened)
    await render(<EntityRef code="91cf6aaa" written="@91cf6aaa" />)
    const eye = host.querySelector(`button[aria-label="${i18n.t('common.peek')}"]`) as HTMLButtonElement
    await act(async () => {
      eye.click()
    })
    expect(opened).toHaveBeenCalledWith({ kind: 'task', id: TASK_ID })
    // No second rendering of the task next to the chip.
    expect(document.body.querySelector('.eref-preview')).toBeNull()
    setOpener(null)
  })
})

describe('in the editor', () => {
  it('the chip is no link: no href, nothing to navigate to', async () => {
    await render(<EntityRef code="91cf6aaa" written="@91cf6aaa" editing />)
    const chipEl = host.querySelector('.eref__chip') as HTMLElement
    expect(chipEl.tagName).toBe('SPAN')
    expect(chipEl.hasAttribute('href')).toBe(false)
    expect(chipEl.hasAttribute('data-entity-route')).toBe(false)
    expect(chipEl.getAttribute('data-entity-prefix')).toBe('91cf6aaa')
  })

  it('a click on a reference inside an editor never opens it, the bar does', async () => {
    const go = vi.fn()
    const opened = vi.fn()
    setOpener(opened)
    function Links() {
      useEntityLinks(go)
      return null
    }
    host.innerHTML = ''
    const content = document.createElement('div')
    content.className = 'cm-content'
    content.innerHTML =
      '<span data-entity-prefix="91cf6aaa">@91cf6aaa</span>' +
      `<span class="eref__bar"><a data-entity-route="/tasks/${TASK_ID}" href="/tasks/${TASK_ID}">↗</a></span>`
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
    expect(opened).not.toHaveBeenCalled()
    ;(content.querySelector('.eref__bar a') as HTMLElement).dispatchEvent(
      new MouseEvent('click', { bubbles: true, cancelable: true, button: 0 }),
    )
    expect(opened).toHaveBeenCalledWith({ kind: 'task', id: TASK_ID })
    setOpener(null)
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
