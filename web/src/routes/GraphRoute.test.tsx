import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'

const { fetchMock } = vi.hoisted(() => {
  const mock = vi.fn()
  globalThis.fetch = mock as unknown as typeof fetch
  return { fetchMock: mock }
})

import { clearSession, setSession } from '../auth/session'
import i18n from '../i18n'
import { GraphRoute } from './GraphRoute'

;(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true

const A = '00000000-0000-4000-8000-000000000001'
const B = '00000000-0000-4000-8000-000000000002'
const posted: unknown[] = []
let ended: unknown[] = []
let host: HTMLDivElement
let root: Root

beforeEach(async () => {
  await i18n.changeLanguage('it')
  setSession({ token: 't', workspaceId: '00000000-0000-4000-8000-0000000000aa' })
  posted.length = 0
  ended = []
  fetchMock.mockImplementation(async (input: unknown) => {
    const req = input as Request
    const path = new URL(req.url, 'http://t').pathname.replace(/^\/api/, '')
    if (req.method === 'POST') posted.push(await req.json())
    const node = (id: string, title: string) => ({ id, title, state: 'todo', blocked: false })
    const body =
      path === '/graph'
        ? { nodes: [node(A, 'Build'), node(B, 'Ship')], edges: [] }
        : path === '/dependencies/ended'
          ? { items: ended, next_cursor: null }
          : path === '/tasks'
          ? [A, B].map((id, i) => ({ id, title: ['Build', 'Ship'][i], state_id: 's', tags: [] }))
          : []
    return new Response(JSON.stringify(body), {
      status: 200,
      headers: { 'content-type': 'application/json' },
    })
  })
  host = document.createElement('div')
  document.body.appendChild(host)
  root = createRoot(host)
})

afterEach(() => {
  act(() => root.unmount())
  host.remove()
  clearSession()
  fetchMock.mockReset()
})

const settle = async () => {
  for (let i = 0; i < 4; i++) await act(async () => new Promise((r) => setTimeout(r, 0)))
}

it('two clicks ask why the second waits, and set nothing without a reason', async () => {
  await act(async () =>
    root.render(
      <MemoryRouter>
        <GraphRoute />
      </MemoryRouter>,
    ),
  )
  await settle()
  for (const i of [0, 1]) {
    const node = host.querySelectorAll('.dag__node--btn')[i]
    await act(async () => node.dispatchEvent(new MouseEvent('click', { bubbles: true })))
  }
  const dialog = document.querySelector('[role=dialog]')!
  expect(dialog.textContent).toContain('«Ship» aspetta che finisca «Build».')
  const add = [...dialog.querySelectorAll('button')].find((b) => b.textContent === i18n.t('waits.add'))!
  expect(add.disabled).toBe(true)
  const why = dialog.querySelector('input')!
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(why, 'it ships it')
    why.dispatchEvent(new Event('input', { bubbles: true }))
  })
  expect(add.disabled).toBe(false)
  await act(async () => add.click())
  await settle()
  expect(posted).toEqual([
    { predecessor_id: A, successor_id: B, type: 'FS', lag_working_minutes: 0, reason: 'it ships it' },
  ])
})

it('lists the waits ended in the workspace, to put one back', async () => {
  ended = [
    {
      id: '00000000-0000-4000-8000-0000000000d1',
      type: 'FS',
      reason: 'it ships it',
      set_by: 'ada',
      set_by_agent: false,
      set_at: '2026-12-19T10:00:00Z',
      predecessor_id: A,
      predecessor_title: 'Build',
      predecessor_state: 'todo',
      successor_id: B,
      successor_title: 'Ship',
      successor_state: 'todo',
      lag_working_minutes: 0,
      ended_by: 'ada',
      ended_by_agent: false,
      ended_at: '2026-12-20T21:23:20Z',
      would_hold: true,
    },
  ]
  await act(async () =>
    root.render(
      <MemoryRouter>
        <GraphRoute />
      </MemoryRouter>,
    ),
  )
  await settle()
  const list = host.querySelector('[data-testid=ended-waits]')!
  expect(list.textContent).toContain('«Ship» aspettava che finisse «Build».')
  expect([...list.querySelectorAll('button')].map((b) => b.textContent)).toEqual([
    i18n.t('waits.putBack'),
  ])
})
