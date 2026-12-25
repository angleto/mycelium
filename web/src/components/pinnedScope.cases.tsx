import { beforeEach, afterEach, describe, expect, it } from 'vitest'
import { act, useEffect, type ReactElement } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { MemoryRouter } from 'react-router-dom'
import { FocusProvider, useFocus } from '../lib/focus'
import { setSession } from '../auth/session'
import i18n from '../i18n'

// The breadth of a pinned list (task c57f6ed7), as cases both lists run:
// PinnedTasks.test.tsx and PinnedNotes.test.tsx each call pinnedScopeCases
// with their own component and their own double of the API, so the same
// promises are checked against each list rather than against the frame
// they share.
//
// The workspace: client C1 with projects P1 and P2, client C2 with P3.
// Four pinned items: one in P1, one tagged with C1 and no project (a note
// can be), one in P2, one in P3.
//
// Seen failing, 2026-12-22, on the tree of this change: with the frame's
// filter removed (every pin shown), 12 of the 29 cases of the two list
// files fail; the other sabotages are recorded in lib/focus.test.tsx.

export type ScopeTag = { id: string; kind: 'client' | 'project'; name: string }
export type ScopeItem = { id: string; title: string; tags: ScopeTag[] }

const C1: ScopeTag = { id: '00000000-0000-4000-8000-0000000000c1', kind: 'client', name: 'C1' }
const C2: ScopeTag = { id: '00000000-0000-4000-8000-0000000000c2', kind: 'client', name: 'C2' }
const P1: ScopeTag = { id: '00000000-0000-4000-8000-0000000000f1', kind: 'project', name: 'P1' }
const P2: ScopeTag = { id: '00000000-0000-4000-8000-0000000000f2', kind: 'project', name: 'P2' }
const P3: ScopeTag = { id: '00000000-0000-4000-8000-0000000000f3', kind: 'project', name: 'P3' }

const ITEMS: ScopeItem[] = [
  { id: '00000000-0000-4000-8000-000000000101', title: 'In P1', tags: [P1] },
  { id: '00000000-0000-4000-8000-000000000102', title: 'Client only', tags: [C1] },
  { id: '00000000-0000-4000-8000-000000000103', title: 'In P2', tags: [P2] },
  { id: '00000000-0000-4000-8000-000000000104', title: 'In P3', tags: [P3, C2] },
]
const ALL = ITEMS.map((x) => x.title)

const WS1 = '00000000-0000-4000-8000-000000000001'
const WS2 = '00000000-0000-4000-8000-000000000002'

type Focus = ReturnType<typeof useFocus>

export function pinnedScopeCases(opts: {
  // The list under test, given the rows the page has loaded.
  render: (fresh: ScopeItem[]) => ReactElement
  // Makes the API double answer these items, pinned in this order.
  seed: (items: ScopeItem[]) => void
}): void {
  describe('breadth of the pinned list (task c57f6ed7)', () => {
    let host: HTMLDivElement
    let root: Root
    let focus: Focus

    // Read back in an effect, not assigned during render: the cases read
    // it only after act() has flushed, which is when effects have run.
    function Probe() {
      const f = useFocus()
      useEffect(() => {
        focus = f
      })
      return null
    }

    async function mount(fresh: ScopeItem[] = []): Promise<void> {
      await act(async () => {
        root.render(
          <MemoryRouter>
            <FocusProvider>
              <Probe />
              {opts.render(fresh)}
            </FocusProvider>
          </MemoryRouter>,
        )
      })
      await act(async () => {
        await new Promise((r) => setTimeout(r, 0))
      })
    }

    // What the AppShell does: the focus, then the client's projects.
    async function focusOn(client: ScopeTag, project: ScopeTag | null): Promise<void> {
      await act(async () => {
        focus.setFocus(client.id, client.name, project?.id ?? '')
      })
      await act(async () => {
        focus.setClientProjectIds(client === C1 ? [P1.id, P2.id] : [P3.id])
      })
    }

    function shown(): string[] {
      return [...host.querySelectorAll('.pinnedwidget .recentrow__title')].map(
        (e) => e.textContent ?? '',
      )
    }

    // By role and accessible name: the breadth icon is the button whose
    // name is one of the three breadths.
    const NAMES = {
      focus: i18n.t('pins.scopeFocus'),
      client: i18n.t('pins.scopeClient'),
      all: i18n.t('pins.scopeAll'),
    }
    function icon(): HTMLButtonElement {
      const names = Object.values(NAMES)
      const found = [...host.querySelectorAll<HTMLButtonElement>('button')].filter((b) =>
        names.includes(b.getAttribute('aria-label') ?? ''),
      )
      expect(found).toHaveLength(1)
      return found[0]
    }
    function hiddenCounter(): HTMLButtonElement | undefined {
      return [...host.querySelectorAll<HTMLButtonElement>('button')].find((b) =>
        /outside this view/.test(b.textContent ?? ''),
      )
    }
    async function press(b: HTMLButtonElement): Promise<void> {
      await act(async () => {
        b.click()
      })
    }

    beforeEach(() => {
      for (const k of Object.keys(localStorage)) {
        if (k.startsWith('mycelium-pin-scope') || k.startsWith('mycelium-focus')) {
          localStorage.removeItem(k)
        }
      }
      setSession({ token: 't', workspaceId: WS1 })
      opts.seed(ITEMS)
      host = document.createElement('div')
      document.body.appendChild(host)
      root = createRoot(host)
    })

    afterEach(() => {
      act(() => root.unmount())
      host.remove()
    })

    it('shows every pin without a focus, and the icon is grey and does nothing', async () => {
      await mount()
      expect(shown()).toEqual(ALL)
      expect(icon().getAttribute('aria-label')).toBe(NAMES.all)
      expect(icon().getAttribute('aria-disabled')).toBe('true')
      await press(icon())
      expect(icon().getAttribute('aria-label')).toBe(NAMES.all)
      expect(shown()).toEqual(ALL)
      expect(hiddenCounter()).toBeUndefined()
    })

    // Without a focus the name, the rows and the count are the same whatever a
    // click does, so what it must not touch is read under the next focus. Seen
    // failing with the `inert` guard taken off PinnedBox.
    it('an inert icon does not change the breadth chosen under a focus', async () => {
      await mount()
      await focusOn(C1, P1)
      await press(icon())
      expect(icon().getAttribute('aria-label')).toBe(NAMES.client)
      await act(async () => {
        focus.setFocus('', '', '')
      })
      expect(icon().getAttribute('aria-disabled')).toBe('true')
      await press(icon())
      await focusOn(C1, P1)
      expect(icon().getAttribute('aria-label')).toBe(NAMES.client)
    })

    it('red on a project shows that project only; yellow its whole client; grey every pin', async () => {
      await mount()
      await focusOn(C1, P1)
      expect(icon().getAttribute('aria-label')).toBe(NAMES.focus)
      expect(icon().className).toContain('pinscope--focus')
      expect(shown()).toEqual(['In P1'])
      expect(hiddenCounter()?.textContent).toBe('3 pinned outside this view')
      await press(icon())
      expect(icon().getAttribute('aria-label')).toBe(NAMES.client)
      expect(icon().className).toContain('pinscope--client')
      expect(shown()).toEqual(['In P1', 'Client only', 'In P2'])
      expect(hiddenCounter()?.textContent).toBe('1 pinned outside this view')
      await press(icon())
      expect(icon().getAttribute('aria-label')).toBe(NAMES.all)
      expect(icon().className).toContain('pinscope--all')
      expect(shown()).toEqual(ALL)
      expect(hiddenCounter()).toBeUndefined()
      await press(icon())
      expect(icon().getAttribute('aria-label')).toBe(NAMES.focus)
    })

    it('red on a client shows the client and its projects, and the cycle skips yellow', async () => {
      await mount()
      await focusOn(C1, null)
      expect(icon().getAttribute('aria-label')).toBe(NAMES.focus)
      expect(icon().getAttribute('aria-disabled')).toBeNull()
      expect(shown()).toEqual(['In P1', 'Client only', 'In P2'])
      await press(icon())
      expect(icon().getAttribute('aria-label')).toBe(NAMES.all)
      expect(shown()).toEqual(ALL)
      await press(icon())
      expect(icon().getAttribute('aria-label')).toBe(NAMES.focus)
    })

    it('the count of hidden pins widens the list to every pin', async () => {
      await mount()
      await focusOn(C2, P3)
      expect(shown()).toEqual(['In P3'])
      await press(hiddenCounter()!)
      expect(icon().getAttribute('aria-label')).toBe(NAMES.all)
      expect(shown()).toEqual(ALL)
    })

    it('keeps the box, with its count, when the breadth hides every pin', async () => {
      opts.seed([ITEMS[3]])
      await mount()
      await focusOn(C1, P1)
      expect(shown()).toEqual([])
      expect(hiddenCounter()?.textContent).toBe('1 pinned outside this view')
    })

    it('survives a reload, per workspace, and a change of focus does not reset it', async () => {
      await mount()
      await focusOn(C1, P1)
      await press(icon())
      expect(icon().getAttribute('aria-label')).toBe(NAMES.client)
      // A client focus has no distinct yellow, so it reads as red, and the
      // stored choice is still yellow when a project narrows it again.
      await focusOn(C1, null)
      expect(icon().getAttribute('aria-label')).toBe(NAMES.focus)
      await focusOn(C1, P2)
      expect(icon().getAttribute('aria-label')).toBe(NAMES.client)
      // Reload: a fresh tree reads the stored choice back.
      act(() => root.unmount())
      root = createRoot(host)
      await mount()
      expect(icon().getAttribute('aria-label')).toBe(NAMES.client)
      // The focus came back from storage too; the client's projects are the
      // sidebar's to push again, as after any reload.
      expect(focus.projectId).toBe(P2.id)
      await focusOn(C1, P2)
      expect(shown()).toEqual(['In P1', 'Client only', 'In P2'])
      // Another workspace has its own focus and its own breadth.
      act(() => root.unmount())
      setSession({ token: 't', workspaceId: WS2 })
      root = createRoot(host)
      await mount()
      await focusOn(C1, P1)
      expect(icon().getAttribute('aria-label')).toBe(NAMES.focus)
    })

    it('follows the item: moved to another client, it leaves the old focus', async () => {
      await mount()
      await focusOn(C1, P1)
      expect(shown()).toEqual(['In P1'])
      // The page's copy is the fresher one, and it now carries P3.
      await mount([{ ...ITEMS[0], tags: [P3, C2] }])
      expect(shown()).toEqual([])
      await focusOn(C2, P3)
      expect(shown()).toEqual(['In P1', 'In P3'])
    })
  })
}
