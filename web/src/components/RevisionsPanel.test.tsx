import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const { fetchMock } = vi.hoisted(() => {
  const mock = vi.fn()
  globalThis.fetch = mock as unknown as typeof fetch
  return { fetchMock: mock }
})

import { clearSession, setSession } from '../auth/session'
import i18n from '../i18n'
import type { components } from '../shared'
import { RevisionsPanel } from './RevisionsPanel'

// The history marks a label a model wrote as generated, and only that one
// (task 160c6565). Observed failing on 2026-12-21 before the marker existed:
// no row carried "generata".

;(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true

type Revision = components['schemas']['RevisionOut']
const TASK = '00000000-0000-4000-8000-0000000000b1'
const rev = (n: number, over: Partial<Revision>): Revision => ({
  id: `00000000-0000-4000-8000-00000000000${n}`,
  entity_kind: 'task',
  entity_id: TASK,
  snapshot: {},
  changed_fields: ['title'],
  channel: 'web',
  actor_id: null,
  actor_kind: 'human_api',
  actor_subject_id: null,
  edit_session_id: null,
  version_from: n,
  version_to: n,
  seq: n,
  edit_count: 1,
  started_at: '2026-12-20T10:00:00Z',
  last_edit_at: '2026-12-20T10:00:00Z',
  sealed_at: '2026-12-20T10:05:00Z',
  restored_from: null,
  summary: null,
  summary_author: null,
  ...over,
})

let server: Revision[] = []
let host: HTMLDivElement
let root: Root

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } })

beforeEach(async () => {
  await i18n.changeLanguage('it')
  setSession({ token: 't', workspaceId: '00000000-0000-4000-8000-0000000000aa' })
  fetchMock.mockImplementation(async (input: unknown) => {
    const req = input as Request
    const path = new URL(req.url, 'http://t').pathname.replace(/^\/api/, '')
    if (req.method === 'GET' && path === `/tasks/${TASK}/revisions`) return json(server)
    return json({})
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

describe('the revision history', () => {
  it("marks a model's label as generated, and no other", async () => {
    server = [
      rev(1, { summary: 'scritta dal modello', summary_author: 'model' }),
      rev(2, { summary: 'scritta da me', summary_author: 'person' }),
      rev(3, { summary: 'migrazione', summary_author: 'system' }),
      rev(4, {}),
    ]
    await act(async () => root.render(<RevisionsPanel kind="task" id={TASK} version={4} />))
    await settle()
    const toggle = host.querySelector<HTMLButtonElement>('button[aria-expanded]')!
    await act(async () => toggle.click())
    await settle()
    const rows = [...host.querySelectorAll('.revision-row')]
    expect(rows).toHaveLength(4)
    const marked = rows.map((r) => r.querySelector('.revision-generated-badge')?.textContent ?? null)
    expect(marked).toEqual(['generata', null, null, null])
  })
})
