// What the guard hands to the login form when it turns someone away, and
// the workspace it opens a link in (at the end of the file).
//
// On the login, one assertion, and it is the half of the connect handshake that has no
// other home: the browser extension's request lives entirely in the QUERY
// of ``/settings/extension?state=&id=``, so a guard that redirects to the
// login form without carrying that query has not postponed the request,
// it has destroyed it.
//
// Scope, stated so the next reader does not over-trust this file: the
// guard is the REAL component here, the login form is not. What the form
// does with the destination is asserted end to end in
// e2e/connect-deep-link.spec.ts, and the hostile inputs to the shared
// helper in lib/returnTo.test.ts.

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom'
import { clearSession, getSession, setSession } from '../auth/session'
import { RequireAuth } from './RequireAuth'
import { safeReturnTo } from '../lib/returnTo'

const fetchMock = vi.hoisted(() => {
  const fn = vi.fn<(...args: unknown[]) => Promise<Response>>()
  globalThis.fetch = fn as unknown as typeof globalThis.fetch
  return fn
})

const CONNECT = '/settings/extension?state=0123456789abcdef&id=abcdefghijklmnop'

// Stands where the login form stands, and reports only what it was
// given. Deliberately not the real form: that one authenticates, and
// this file is about what reaches it.
function LoginProbe() {
  const state = useLocation().state as { returnTo?: unknown } | null
  return <p id="probe">{safeReturnTo(state?.returnTo, 'NOTHING-CARRIED')}</p>
}

function Protected() {
  return <p id="protected">the guarded page</p>
}

let host: HTMLDivElement
let root: Root

beforeEach(() => {
  // No session in storage: auth/session reads localStorage at import and
  // getSession() answers null, which is the state the guard reacts to.
  localStorage.clear()
  host = document.createElement('div')
  document.body.appendChild(host)
  root = createRoot(host)
})

afterEach(() => {
  act(() => root.unmount())
  host.remove()
})

function renderAt(path: string) {
  act(() => {
    root.render(
      <MemoryRouter initialEntries={[path]}>
        <Routes>
          <Route path="/login" element={<LoginProbe />} />
          <Route element={<RequireAuth />}>
            <Route path="/settings/extension" element={<Protected />} />
            <Route path="/notes" element={<Protected />} />
          </Route>
        </Routes>
      </MemoryRouter>,
    )
  })
}

describe('RequireAuth', () => {
  it('carries the refused address, query and all, to the login form', () => {
    renderAt(CONNECT)
    expect(host.querySelector('#protected')).toBeNull()
    expect(host.querySelector('#probe')?.textContent).toBe(CONNECT)
  })

  it('carries a plain route too, so this is not a special case for one page', () => {
    renderAt('/notes')
    expect(host.querySelector('#probe')?.textContent).toBe('/notes')
  })
})

describe('a link that names its workspace', () => {
  const HERE = '00000000-0000-4000-8000-0000000000aa'
  const THERE = '00000000-0000-4000-8000-0000000000bb'
  // The workspace each mounted page saw as active, in order.
  let seen: (string | undefined)[]

  function Page() {
    const { pathname, search, hash } = useLocation()
    seen.push(getSession()?.workspaceId)
    return <p id="page">{`${pathname}${search}${hash}`}</p>
  }

  async function open(path: string, mine: string[]) {
    fetchMock.mockImplementation(() =>
      Promise.resolve(
        new Response(
          JSON.stringify(mine.map((id) => ({ id, name: id, status: 'active', role: 'member' }))),
          { headers: { 'Content-Type': 'application/json' } },
        ),
      ),
    )
    await act(async () => {
      root.render(
        <MemoryRouter initialEntries={[path]}>
          <Routes>
            <Route element={<RequireAuth />}>
              <Route path="/sessions" element={<Page />} />
              <Route path="/tasks/:id" element={<Page />} />
            </Route>
          </Routes>
        </MemoryRouter>,
      )
      await new Promise((r) => setTimeout(r, 0))
    })
    await act(async () => {
      await new Promise((r) => setTimeout(r, 0))
    })
  }

  beforeEach(() => {
    seen = []
    setSession({ token: 't', workspaceId: HERE })
  })
  afterEach(() => clearSession())

  // Seen failing on 072986a5: both pages mounted in HERE and stayed there.
  it.each([
    [`/sessions?workspace=${THERE}&session=s1`, '/sessions?session=s1'],
    [`/tasks/t1?workspace=${THERE}#c`, '/tasks/t1#c'],
  ])('opens %s there, and no page is mounted before', async (link, address) => {
    await open(link, [HERE, THERE])
    expect(host.querySelector('#page')?.textContent).toBe(address)
    expect(new Set(seen)).toEqual(new Set([THERE]))
  })

  it('leaves a person free to pick another workspace afterwards', async () => {
    await open(`/sessions?workspace=${THERE}&session=s1`, [HERE, THERE])
    act(() => setSession({ token: 't', workspaceId: HERE }))
    expect(getSession()?.workspaceId).toBe(HERE)
    expect(seen.at(-1)).toBe(HERE)
  })

  it("brings back to one of theirs a person whose link names someone else's", async () => {
    await open(`/sessions?workspace=${THERE}&session=s1`, [HERE])
    expect(getSession()?.workspaceId).toBe(HERE)
    expect(host.querySelector('#page')).not.toBeNull()
  })
})
