import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { MemoryRouter } from 'react-router-dom'
import type { Lease, Possession } from '../shared'
import { clearSession, setSession, setWorkspaceRole } from '../auth/session'
import i18n from '../i18n'

// The bar of a held task: who may free it, as whom the request is made, and
// that its outcome is said where the button was (task 32f751d7). Seen failing
// before it: the request carried no role, and the outcome was written at the
// foot of the page.

const membership = vi.hoisted(() => ({ role: 'owner' as string | undefined }))
vi.mock('../auth/useMyWorkspace', () => ({
  useMyWorkspace: () => ({ ws: membership.role ? { my_role: membership.role } : null }),
}))
const fetchMock = vi.hoisted(() => {
  const fn = vi.fn<(...args: unknown[]) => Promise<Response>>()
  globalThis.fetch = fn as unknown as typeof globalThis.fetch
  return fn
})

import { TaskHold } from './TaskHold'

const TASK = '00000000-0000-4000-8000-00000000f0e1'
const SESSION = '00000000-0000-4000-8000-0000000000e1'

function lease(over: Partial<Lease> = {}): Possession {
  return {
    kind: 'held',
    lease: {
      id: 'lease-1',
      task_id: TASK,
      holder_label: 'cc-7',
      holder_session_id: SESSION,
      expires_at: '2026-12-25T12:00:00Z',
      ...over,
    } as Lease,
  }
}

let host: HTMLDivElement
let root: Root
let asked: Request[]
const changed = vi.fn(async () => {})

function answers(status: number, body: unknown) {
  fetchMock.mockImplementation(async (input: unknown, init?: unknown) => {
    asked.push(input instanceof Request ? input : new Request(String(input), init as RequestInit))
    return new Response(JSON.stringify(body), {
      status,
      headers: { 'content-type': 'application/json' },
    })
  })
}

async function show(possession: Possession | null) {
  await act(async () => {
    root.render(
      <MemoryRouter>
        <TaskHold taskId={TASK} possession={possession} onChanged={changed} />
      </MemoryRouter>,
    )
  })
}

const status = () => host.querySelector('[role="status"]')!
const button = () => host.querySelector('button')
async function press() {
  await act(async () => {
    button()!.click()
    await new Promise((r) => setTimeout(r, 0))
  })
}

beforeEach(async () => {
  await i18n.changeLanguage('en')
  setSession({ token: 't', workspaceId: '00000000-0000-4000-8000-000000000001' })
  setWorkspaceRole('')
  membership.role = 'owner'
  asked = []
  changed.mockClear()
  answers(200, { release_reason: 'preempted' })
  host = document.createElement('div')
  document.body.appendChild(host)
  root = createRoot(host)
})

afterEach(() => {
  act(() => root.unmount())
  host.remove()
  setWorkspaceRole('')
  clearSession()
})

describe('TaskHold', () => {
  it('asks as the owner, for this request only, when the owner acts as a member', async () => {
    await show(lease())
    expect(button()!.textContent).toBe('Take it back as the owner')
    await press()
    expect(asked).toHaveLength(1)
    expect(new URL(asked[0].url).pathname).toMatch(new RegExp(`/tasks/${TASK}/leases/preempt$`))
    expect(asked[0].headers.get('x-workspace-role')).toBe('owner')
  })

  it('says it is free where the button was, in the region that was already there', async () => {
    setWorkspaceRole('owner')
    await show(lease())
    expect(button()!.textContent).toBe('Take it back')
    const region = status()
    expect(region.textContent).toMatch(/^Held by cc-7 until /)
    await press()
    expect(status()).toBe(region)
    expect(region.textContent).toBe('Taken back from cc-7. The task is free.')
    expect(document.activeElement).toBe(region)
    expect(button()).toBeNull()
    expect(changed).toHaveBeenCalledOnce()

    // Read again: the task is free, and the answer stays.
    await show(null)
    expect(region.textContent).toBe('Taken back from cc-7. The task is free.')
    // Until somebody else takes it.
    await show(lease({ id: 'lease-2', holder_label: 'cc-8' }))
    expect(region.textContent).toMatch(/^Held by cc-8 until /)
    expect(button()).not.toBeNull()
  })

  it('says why it was refused, beside the button, which stays', async () => {
    answers(403, { code: 'rbac.role_insufficient', detail: 'Role member is insufficient' })
    await show(lease())
    await press()
    const alert = host.querySelector('[role="alert"]')!
    expect(alert.textContent).toBe('Only an owner of the workspace can take it back.')
    expect(alert.parentElement).toBe(button()!.parentElement)
    expect(status().textContent).toMatch(/^Held by cc-7 until /)
    expect(changed).not.toHaveBeenCalled()
  })

  it('says the holder had let go already, and reads the task again', async () => {
    answers(404, { code: 'task.lease.not_held', detail: 'not held' })
    await show(lease())
    await press()
    expect(status().textContent).toBe(
      'cc-7 was no longer holding it: there was nothing to take back.',
    )
    expect(changed).toHaveBeenCalledOnce()
  })

  it('tells a member who can do it instead of offering a button that is refused', async () => {
    membership.role = 'member'
    await show(lease())
    expect(button()).toBeNull()
    expect(host.textContent).toContain('Only an owner of the workspace can take it back.')
    // While the membership is not known, neither is said.
    membership.role = undefined
    await show(lease())
    expect(button()).toBeNull()
    expect(host.textContent).not.toContain('Only an owner')
  })

  it('leads to the session that holds it, or says there is none', async () => {
    await show(lease())
    expect(host.querySelector('a')!.getAttribute('href')).toBe(`/sessions?session=${SESSION}`)
    await show(lease({ holder_session_id: null }))
    expect(host.querySelector('a')).toBeNull()
    expect(host.textContent).toContain('This agent opened no session')
  })
})
