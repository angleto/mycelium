import React, { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const { fetchMock } = vi.hoisted(() => {
  const mock = vi.fn()
  globalThis.fetch = mock as unknown as typeof fetch
  return { fetchMock: mock }
})

import { clearSession, setSession } from '../auth/session'
import i18n from '../i18n'
import type { components } from '../shared'
import { EndedWaits } from './EndedWaits'
import { type EndedWait, useEndWait } from './useEndWait'

// A wait ended is found again after the page that ended it is gone, said in
// the past tense, and put back with the same confirmation as an end
// (docs/adr/0129). Found by a person's trial in production on 2026-12-20.

;(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true

type Ended = components['schemas']['Ended']
const TASK = '00000000-0000-4000-8000-0000000000b1'
const ended = (n: number, over: Partial<Ended> = {}): Ended => ({
  id: `00000000-0000-4000-8000-00000000000${n}`,
  type: 'FS',
  reason: 'it reads what that writes',
  set_by: 'ada',
  set_by_agent: false,
  set_at: '2026-12-19T10:00:00Z',
  predecessor_id: `00000000-0000-4000-8000-00000000001${n}`,
  predecessor_title: `first ${n}`,
  predecessor_state: 'todo',
  successor_id: TASK,
  successor_title: 'second',
  successor_state: 'todo',
  lag_working_minutes: 0,
  ended_by: 'bob',
  ended_by_agent: false,
  ended_at: '2026-12-20T21:23:20Z',
  would_hold: true,
  ...over,
})

let server: Ended[] = []
let refuse: string | null = null
const reads: string[] = []
const writes: string[] = []
let host: HTMLDivElement
let root: Root

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } })

beforeEach(async () => {
  await i18n.changeLanguage('it')
  setSession({ token: 't', workspaceId: '00000000-0000-4000-8000-0000000000aa' })
  server = []
  refuse = null
  reads.length = 0
  writes.length = 0
  fetchMock.mockImplementation(async (input: unknown) => {
    const req = input as Request
    const url = new URL(req.url, 'http://t')
    const path = url.pathname.replace(/^\/api/, '')
    if (req.method === 'GET' && path === '/dependencies/ended') {
      reads.push(url.search)
      const limit = Number(url.searchParams.get('limit'))
      const from = Number(url.searchParams.get('cursor') ?? 0)
      const items = server.slice(from, from + limit)
      const more = from + limit < server.length
      return json({ items, next_cursor: more ? String(from + limit) : null })
    }
    if (req.method === 'GET') return json([])
    if (req.method === 'POST' && path === '/dependencies/restore') {
      const body = (await req.json()) as { dependency_id: string }
      writes.push(body.dependency_id)
      if (refuse) return json({ code: 'dependency.exists', detail: refuse }, 409)
      server = server.filter((e) => e.id !== body.dependency_id)
      return json({})
    }
    if (req.method === 'DELETE') return new Response(null, { status: 204 })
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
const button = (name: string, within: ParentNode = document) =>
  [...within.querySelectorAll('button')].filter((b) => b.textContent === name)
const click = async (b: HTMLElement) => {
  await act(async () => b.click())
  await settle()
}
const dialog = () => document.querySelector('[role=dialog]')

/** A page: the list, the gesture, and a way to end a wait as the notice does. */
function Page({ toEnd, onChanged }: { toEnd?: EndedWait; onChanged: () => void }) {
  const [n, setN] = React.useState(0)
  const { ask, askBack, ui } = useEndWait(async () => {
    setN((x) => x + 1)
    onChanged()
  })
  return (
    <>
      {toEnd && <button onClick={() => ask(toEnd)}>end it</button>}
      <EndedWaits taskId={TASK} readAgain={n} askBack={askBack} />
      {ui}
    </>
  )
}

const show = async (node: React.ReactNode) => {
  await act(async () => root.render(<MemoryRouter>{node}</MemoryRouter>))
  await settle()
}

describe('the waits ended on a task', () => {
  it('says nothing when there are none', async () => {
    await show(<Page onChanged={() => {}} />)
    expect(host.textContent).toBe('')
    expect(reads).toEqual([`?task_id=${TASK}&limit=5`])
  })

  it('says each in the past tense, why, who set it and who ended it', async () => {
    server = [ended(1), ended(2, { ended_by: 'bot', ended_by_agent: true, type: 'SS' })]
    await show(<Page onChanged={() => {}} />)
    const rows = [...host.querySelectorAll('[data-testid=ended-waits] li')].map((r) => r.textContent)
    expect(rows[0]).toContain('«second» aspettava che finisse «first 1».')
    expect(rows[0]).toContain('Perché: «it reads what that writes».')
    expect(rows[0]).toContain('Messa da ada')
    expect(rows[0]).toContain('Tolta da bob')
    expect(rows[1]).toContain('«second» aspettava che iniziasse «first 2».')
    expect(rows[1]).toContain('Tolta da un agente (bot)')
    // Never in the words of a wait in place.
    expect(host.textContent).not.toContain('aspetta che')
  })

  it('puts one back only once confirmed, and reads what is true after', async () => {
    server = [ended(1), ended(2)]
    const changed = vi.fn()
    await show(<Page onChanged={changed} />)
    await click(button('Rimetti l’attesa', host)[1])
    const asked = dialog()!
    expect(asked.textContent).toContain('Rimettere l’attesa?')
    expect(asked.textContent).toContain('«second» aspetta che finisca «first 2».')
    expect(asked.textContent).toContain('«second» non potrà iniziare finché l’attesa non finisce.')
    expect(writes).toEqual([])
    await click(button('Rimetti l’attesa', asked)[0])
    expect(writes).toEqual([ended(2).id])
    expect(dialog()).toBeNull()
    expect(changed).toHaveBeenCalledTimes(1)
    expect(host.textContent).toContain('first 1')
    expect(host.textContent).not.toContain('first 2')
  })

  it('says when putting it back holds nothing', async () => {
    server = [ended(1, { would_hold: false })]
    await show(<Page onChanged={() => {}} />)
    await click(button('Rimetti l’attesa', host)[0])
    expect(dialog()!.textContent).toContain('Ora non trattiene niente')
  })

  it('shows a refusal in the question and changes nothing', async () => {
    server = [ended(1)]
    const changed = vi.fn()
    await show(<Page onChanged={changed} />)
    await click(button('Rimetti l’attesa', host)[0])
    refuse = 'la stessa attesa è stata rimessa nel frattempo'
    await click(button('Rimetti l’attesa', dialog()!)[0])
    expect(dialog()!.textContent).toContain(refuse)
    expect(changed).not.toHaveBeenCalled()
  })

  it('drops the undo of a wait put back from the list, which would still say it is gone', async () => {
    const w: EndedWait = {
      id: ended(1).id,
      type: 'FS',
      reason: null,
      predecessor_title: 'first 1',
      successor_title: 'second',
      holding: true,
      other_holds: 0,
    }
    await show(<Page toEnd={w} onChanged={() => {}} />)
    await click(button('end it')[0])
    server = [ended(1)]
    await click(button('Non aspettare più', dialog()!)[0])
    expect(host.textContent).toContain('«second» non aspetta più «first 1».')
    // The end read the list again, and it is there.
    expect(host.querySelector('[data-testid=ended-waits]')!.textContent).toContain('first 1')
    await click(button('Rimetti l’attesa', host.querySelector('[data-testid=ended-waits]')!)[0])
    await click(button('Rimetti l’attesa', dialog()!)[0])
    expect(host.textContent).not.toContain('non aspetta più')
    expect(host.querySelector('[data-testid=ended-waits]')).toBeNull()
  })

  it('shows the earlier ones a page at a time', async () => {
    server = [1, 2, 3, 4, 5, 6, 7].map((n) => ended(n))
    await show(<Page onChanged={() => {}} />)
    expect(host.querySelectorAll('[data-testid=ended-waits] li')).toHaveLength(5)
    await click(button('Mostra le precedenti')[0])
    expect(host.querySelectorAll('[data-testid=ended-waits] li')).toHaveLength(7)
    expect(button('Mostra le precedenti')).toHaveLength(0)
  })
})
