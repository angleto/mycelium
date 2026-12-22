import { afterEach, beforeEach, describe, expect, it } from 'vitest'
import { act, useEffect } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { FocusProvider, useFocus } from './focus'
import { carriesAny } from './focusScope'
import { clearSession, setSession } from '../auth/session'

// The one membership rule every focused view uses (task c57f6ed7).
//
// The rule's case that decided it: an item tagged with the client and no
// project. The quick add on /tasks makes exactly that under a client focus
// (TasksRoute, "Focus-mode sync"), and before the rule was one, /tasks and
// the graph hid it under that very focus while /notes and /garden showed
// a note tagged the same way.
//
// Seen failing, 2026-12-22, on the tree of this change: with the client tag
// taken out of the client scope (the old /tasks rule), the client-focus
// cases of inFocus below fail.

const WS = '00000000-0000-4000-8000-000000000001'
const C1 = '00000000-0000-4000-8000-0000000000c1'
const P1 = '00000000-0000-4000-8000-0000000000f1'
const P2 = '00000000-0000-4000-8000-0000000000f2'
const P3 = '00000000-0000-4000-8000-0000000000f3'
const tag = (id: string) => [{ id }]

type Focus = ReturnType<typeof useFocus>

let host: HTMLDivElement
let root: Root
let a: Focus

// Read back in an effect, not assigned during render: the test reads the
// value only after act() has flushed, which is when effects have run.
function A() {
  const f = useFocus()
  useEffect(() => {
    a = f
  })
  return null
}
async function mount(): Promise<void> {
  await act(async () => {
    root.render(
      <FocusProvider>
        <A />
      </FocusProvider>,
    )
  })
}

async function focusOn(client: string, project: string): Promise<void> {
  await act(async () => {
    a.setFocus(client, 'C1', project)
  })
  await act(async () => {
    a.setClientProjectIds([P1, P2])
  })
}

beforeEach(() => {
  localStorage.clear()
  setSession({ token: 't', workspaceId: WS })
  host = document.createElement('div')
  document.body.appendChild(host)
  root = createRoot(host)
})

afterEach(() => {
  act(() => root.unmount())
  host.remove()
  clearSession()
})

describe('carriesAny', () => {
  it('is true when one tag is in the scope, false otherwise and on no tags', () => {
    expect(carriesAny(tag(P1), [P1, P2])).toBe(true)
    expect(carriesAny([{ id: P3 }, { id: P2 }], [P1, P2])).toBe(true)
    expect(carriesAny(tag(P3), [P1, P2])).toBe(false)
    expect(carriesAny([], [P1])).toBe(false)
    expect(carriesAny(null, [P1])).toBe(false)
    expect(carriesAny(undefined, [P1])).toBe(false)
  })
})

describe('inFocus', () => {
  it('lets everything through without a focus', async () => {
    await mount()
    expect(a.inFocus(tag(P3))).toBe(true)
    expect(a.inFocus([])).toBe(true)
  })

  it('under a client: the client tag or one of its projects, not another client', async () => {
    await mount()
    await focusOn(C1, '')
    expect(a.inFocus(tag(C1))).toBe(true)
    expect(a.inFocus(tag(P1))).toBe(true)
    expect(a.inFocus(tag(P2))).toBe(true)
    expect(a.inFocus(tag(P3))).toBe(false)
    expect(a.inFocus([])).toBe(false)
  })

  it('under a project: that project only, not the client tag alone', async () => {
    await mount()
    await focusOn(C1, P1)
    expect(a.inFocus(tag(P1))).toBe(true)
    expect(a.inFocus(tag(C1))).toBe(false)
    expect(a.inFocus(tag(P2))).toBe(false)
  })

  it('agrees with the scope sent to the server for the same focus', async () => {
    await mount()
    await focusOn(C1, '')
    expect([...a.scopeTagIds].sort()).toEqual([C1, P1, P2].sort())
    await focusOn(C1, P1)
    expect(a.scopeTagIds).toEqual([P1])
  })
})
