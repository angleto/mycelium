// The selection's loops other than the move (archive here; tag, patch and
// delete share its settleItem): with the network down, each task's request
// is a refused item, the loop completes, its result line is written, and
// nothing escapes the button's handler. Observed failing against 5750361c,
// where a request that threw left the loop as an unhandled rejection and no
// result line (follow-up of the second verification of task 774fed68).

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { MemoryRouter } from 'react-router-dom'
import { clearSession, setSession } from '../auth/session'
import i18n from '../i18n'

const fetchMock = vi.hoisted(() => {
  const fn = vi.fn<(...args: unknown[]) => Promise<Response>>()
  globalThis.fetch = fn as unknown as typeof globalThis.fetch
  return fn
})
vi.setConfig({ testTimeout: 30_000 })

const { TasksRoute } = await import('./TasksRoute')

const task = (id: string, title: string) => ({
  id,
  title,
  description: null,
  state: 'todo',
  state_id: 's-todo',
  version: 1,
  tags: [],
  checklist: [],
  importance: 2,
  urgency: 2,
  priority: 4,
  created_at: '2026-12-01T00:00:00Z',
  updated_at: '2026-12-01T00:00:00Z',
})
const TASKS = [task('t-a', 'TASK-A'), task('t-b', 'TASK-B'), task('t-c', 'TASK-C')]

let networkDown = false
const archivePosts: string[] = []

const json = (b: unknown, status = 200) =>
  new Response(JSON.stringify(b), { status, headers: { 'Content-Type': 'application/json' } })

function answerAll(): void {
  fetchMock.mockImplementation(async (input: unknown) => {
    const req = input as Request
    const path = new URL(req.url, 'http://t').pathname.replace(/^\/api/, '')
    const m = path.match(/^\/tasks\/([^/]+)\/archive$/)
    if (req.method === 'POST' && m) archivePosts.push(m[1])
    if (networkDown) throw new TypeError('Failed to fetch')
    if (path === '/tasks') return json(TASKS)
    if (path === '/workflows') return json([{ id: 'wf', name: 'Default', is_default: true }])
    if (path === '/workflows/wf/states')
      return json([{ id: 's-todo', name: 'todo', ord: 0, is_initial: true, is_terminal: false }])
    if (path === '/workspaces/me') return json({ id: 'ws-1', name: 'W', settings: {} })
    if (path === '/tasks/decisions') return json({ decisions: [] })
    if (path === '/tasks/waiting-for-person') return json({ tasks: [], total: 0 })
    if (path === '/sessions') return json({ sessions: [] })
    if (path === '/activity/watermark') return json({})
    return json([])
  })
}

let host: HTMLDivElement
let root: Root
// Node's process, typed here: the web tsconfig carries no Node types.
type Listener = (r: unknown) => void
const proc = (
  globalThis as unknown as {
    process: { on: (e: string, f: Listener) => void; off: (e: string, f: Listener) => void }
  }
).process
const unhandled: unknown[] = []
const onUnhandled = (r: unknown) => unhandled.push(r)

beforeEach(async () => {
  await i18n.changeLanguage('en')
  localStorage.setItem('mycelium.tasks.view', 'list')
  setSession({ token: 't', workspaceId: 'ws-1' })
  networkDown = false
  archivePosts.length = 0
  unhandled.length = 0
  answerAll()
  host = document.createElement('div')
  document.body.appendChild(host)
  root = createRoot(host)
  proc.on('unhandledRejection', onUnhandled)
})
afterEach(() => {
  act(() => root.unmount())
  host.remove()
  fetchMock.mockReset()
  clearSession()
  proc.off('unhandledRejection', onUnhandled)
})

async function flush(n = 6) {
  for (let i = 0; i < n; i++) {
    await act(async () => {
      await new Promise((r) => setTimeout(r, 5))
    })
  }
}

describe('TasksRoute bulk archive', () => {
  it('network down: every task refused, the loop completes and reports, nothing escapes', async () => {
    act(() =>
      root.render(
        <MemoryRouter initialEntries={['/tasks']}>
          <TasksRoute />
        </MemoryRouter>,
      ),
    )
    await flush(10)
    const boxes = [...host.querySelectorAll<HTMLInputElement>('input.taskrow__sel')]
    expect(boxes).toHaveLength(TASKS.length)
    for (const b of boxes) await act(async () => b.click())
    const archive = [...host.querySelectorAll('button')].find(
      (b) => b.textContent === i18n.t('tasks.bulkArchive'),
    )!
    networkDown = true
    await act(async () => archive.click())
    await flush()
    expect(archivePosts).toEqual(['t-a', 't-b', 't-c'])
    expect(host.textContent).toContain(i18n.t('tasks.bulkResult', { applied: 0, skipped: 3 }))
    expect(unhandled).toEqual([])
  })
})
