// The quick switcher puts the most probable row first (task cf2e1540).
//
// Observed failing on 2.6 at c25732d6: the palette grouped rows into a task
// section before a note section and cut the list at 20, so a note's exact
// code, cited in the text of 25 tasks, came after them and was not shown.
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { MemoryRouter } from 'react-router-dom'
import '../i18n'
import i18n from '../i18n'

const NOTE_ID = 'abcdef12-0000-4000-8000-000000000000'
const taskId = (i: number) => `00000000-0000-4000-8000-${String(i).padStart(12, '0')}`

type Hit = { kind: string; task_id?: string; note_id?: string; title: string }
let serverHits: Hit[] = []
const searchMock = vi.fn<(...a: unknown[]) => Promise<Hit[]>>(async () => serverHits)

vi.mock('../api/client', () => ({
  api: {
    GET: vi.fn(async () => ({
      data: Array.from({ length: 25 }, (_, i) => ({ id: taskId(i), title: `task ${i}` })),
    })),
  },
  logSearchClick: vi.fn(),
  SEARCH_PAGE: 100,
  searchTasksByText: (...a: unknown[]) => searchMock(...a),
  workspaceHeader: () => ({}),
}))
vi.mock('../api/notes', () => ({ findNotes: vi.fn(async () => []) }))
vi.mock('../lib/prefixLookup', async () => {
  const { parsePrefixQuery } = await import('../shared')
  return {
    RESOLVE_ID: {},
    isPrefixCandidate: (s: string) => /^[0-9a-f]{4,}$/.test(s),
    parsePrefixQuery,
    lookupPrefix: vi.fn(async () => ({
      matches: [
        { kind: 'note', id: NOTE_ID, title: 'The note', route_url: `/notes/${NOTE_ID}` },
      ],
    })),
  }
})
vi.mock('../lib/recents', () => ({ resolveRecents: async () => [], pushRecent: vi.fn() }))
vi.mock('../lib/open', () => ({ openEntity: vi.fn(), targetOfPath: () => null }))

import { lookupPrefix } from '../lib/prefixLookup'
import { CommandPalette } from './CommandPalette'
import { ModalShell } from './ModalShell'

async function typeQuery(q: string) {
  await act(async () => {
    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'k', ctrlKey: true }))
  })
  const input = document.querySelector<HTMLInputElement>('.cmdk__input')
  if (!input) throw new Error('palette did not open')
  await act(async () => {
    const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')?.set
    setter?.call(input, q)
    input.dispatchEvent(new Event('input', { bubbles: true }))
  })
  // The server branch is debounced by 220 ms.
  await act(async () => {
    await new Promise((r) => setTimeout(r, 300))
  })
}

function rowTitles(): string[] {
  return [...document.querySelectorAll('.cmdk__row .cmdk__title')].map((e) => e.textContent ?? '')
}

describe('CommandPalette order', () => {
  let host: HTMLDivElement
  let root: Root

  beforeEach(async () => {
    await i18n.changeLanguage('en')
    host = document.createElement('div')
    document.body.appendChild(host)
    root = createRoot(host)
    await act(async () => {
      root.render(
        <MemoryRouter>
          <CommandPalette />
        </MemoryRouter>,
      )
    })
  })

  afterEach(() => {
    act(() => root.unmount())
    host.remove()
  })

  // Seen failing on e482d18c: the focus went to the window's Close button, and
  // the browser run 51692469214 found the input without it (task bfb32003).
  it('keeps the focus when a window mounts under it, and the window takes it otherwise', async () => {
    const within = (open: boolean) => (
      <MemoryRouter>
        <CommandPalette />
        {open && (
          <ModalShell title="A task" onClose={() => {}}>
            <p>body</p>
          </ModalShell>
        )}
      </MemoryRouter>
    )
    await act(async () => root.render(within(true)))
    expect(document.activeElement?.closest('.modal__backdrop')).not.toBeNull()
    await act(async () => root.render(within(false)))

    await typeQuery('task')
    const input = document.querySelector('.cmdk__input')
    expect(document.activeElement).toBe(input)
    await act(async () => root.render(within(true)))
    expect(document.querySelector('.modal__backdrop')).not.toBeNull()
    expect(document.activeElement).toBe(input)
  })

  // Seen failing while the focus waited for the next frame: a browser run typed
  // a code right after the shortcut and the box held it without its first
  // character (task f1b33203).
  it('has the focus in the box as soon as it is on the page', async () => {
    let focused: Element | null = null
    const seen = new MutationObserver(() => {
      if (document.querySelector('.cmdk__input')) focused ??= document.activeElement
    })
    seen.observe(host, { childList: true, subtree: true })
    await act(async () => {
      document.dispatchEvent(new KeyboardEvent('keydown', { key: 'k', ctrlKey: true }))
    })
    seen.disconnect()
    expect(focused).toBe(document.querySelector('.cmdk__input'))
  })

  it('puts the note whose code is the query first, before 25 tasks citing it', async () => {
    serverHits = [
      ...Array.from({ length: 25 }, (_, i) => ({
        kind: 'task',
        task_id: taskId(i),
        title: `task ${i} cites abcdef12`,
      })),
      { kind: 'note', note_id: NOTE_ID, title: 'The note' },
    ]
    await typeQuery('abcdef12')
    const titles = rowTitles()
    expect(titles[0]).toBe('The note')
    expect(titles.length).toBe(26) // nothing cut at 20
    expect(titles.slice(1).every((t) => t.startsWith('task '))).toBe(true)
  })

  // Seen failing before the palette caught it: it said "No results" for a code
  // it had not been able to ask about, and the rejection reached the window.
  it('says a code could not be looked up, instead of that nothing has it', async () => {
    serverHits = []
    vi.mocked(lookupPrefix).mockRejectedValueOnce(new TypeError('Failed to fetch'))
    await typeQuery('dddd1111')
    expect(document.querySelector('.cmdk__empty')?.textContent).toBe(i18n.t('cmdk.codeFailed'))
    await act(async () => {
      document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' }))
    })
    vi.mocked(lookupPrefix).mockResolvedValueOnce(null)
    await typeQuery('dddd2222')
    expect(document.querySelector('.cmdk__empty')?.textContent).toBe(i18n.t('cmdk.codeFailed'))
  })

  it('mixes tasks and notes in the order of the server', async () => {
    serverHits = [
      { kind: 'note', note_id: NOTE_ID, title: 'alpha note' },
      { kind: 'task', task_id: taskId(1), title: 'alpha task' },
      { kind: 'note', note_id: 'abcdef12-0000-4000-8000-000000000001', title: 'alpha second note' },
    ]
    await typeQuery('alpha')
    expect(rowTitles().slice(0, 3)).toEqual(['alpha note', 'alpha task', 'alpha second note'])
  })

  it('loads the next page of the same ranking instead of stopping', async () => {
    const page = (from: number) =>
      Array.from({ length: 100 }, (_, i) => ({
        kind: 'task',
        task_id: taskId(from + i),
        title: `deep ${from + i}`,
      }))
    searchMock.mockImplementation(async (...a: unknown[]) => page((a[3] as number | undefined) ?? 0))
    await typeQuery('deep')
    expect(rowTitles().length).toBe(100)
    const more = document.querySelector<HTMLButtonElement>('.cmdk__more button')
    expect(more).not.toBeNull()
    await act(async () => {
      more?.click()
    })
    expect(searchMock.mock.calls.at(-1)?.[3]).toBe(100)
    expect(rowTitles().length).toBe(200)
    expect(rowTitles()[100]).toBe('deep 100')
    searchMock.mockImplementation(async () => serverHits)
  })
})
