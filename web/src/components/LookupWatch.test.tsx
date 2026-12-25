import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act, type ReactElement } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { MemoryRouter } from 'react-router-dom'
import { EditorState } from '@codemirror/state'
import { EditorView } from '@codemirror/view'
import { clearSession, setSession } from '../auth/session'
import i18n from '../i18n'
import { markdownSourceExtensions } from '../lib/markdownSource/extensions'
import { _clearCacheForTest } from '../lib/prefixLookup'

// The state of a task in the quick switcher and in the chips is the one it has
// now (task d364a976). The server is faked under `fetch`, so the cache, the
// tasks counter and the requests are the real ones.
//
// Seen failing on 983e654b: a task looked up in `verify` and then closed stayed
// `verify` in the switcher and open in every chip until the page was reloaded.

const fetchMock = vi.hoisted(() => {
  const fn = vi.fn<typeof globalThis.fetch>()
  globalThis.fetch = fn
  return fn
})

import { api, workspaceHeader } from '../api/client'
import { CommandPalette } from './CommandPalette'
import { EntityRef } from './EntityRef'
import { LookupWatch } from './LookupWatch'

const CODE = '5704d925'
const TASK = `${CODE}-0000-4000-8000-000000000001`
const NOTE_CODE = 'abcdef12'

const server = { state: 'verify', changes: 0, lookups: [] as string[], probes: 0, down: false }

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } })

beforeEach(async () => {
  await i18n.changeLanguage('en')
  _clearCacheForTest()
  Object.assign(server, { state: 'verify', changes: 0, lookups: [], probes: 0, down: false })
  setSession({ token: 't', workspaceId: 'ws-1', refreshToken: 'r' })
  fetchMock.mockImplementation(async (input) => {
    const url = new URL(input instanceof Request ? input.url : String(input), 'http://localhost')
    const path = url.pathname.replace('/api', '')
    if (path === '/activity/watermark') {
      server.probes += 1
      return json({ since: '2026-12-25T10:00:00Z', changes: server.changes })
    }
    if (path.startsWith('/lookup/')) {
      const prefix = path.split('/')[2]
      server.lookups.push(prefix)
      if (server.down) return json({}, 503)
      const isTask = prefix === CODE
      return json({
        prefix,
        matches: [
          {
            kind: isTask ? 'task' : 'note',
            id: isTask ? TASK : `${prefix}-0000-4000-8000-000000000002`,
            title: isTask ? 'The task' : 'The note',
            state_name: isTask ? server.state : null,
            is_terminal: isTask ? server.state === 'done' : null,
            is_archived: false,
            is_deleted: false,
            route_url: isTask ? `/tasks/${TASK}` : `/notes/${prefix}`,
          },
        ],
      })
    }
    if (path === `/tasks/${TASK}/state`) {
      server.state = 'done'
      return json({ id: TASK })
    }
    return json(path.startsWith('/notes') ? { items: [] } : [])
  })
})

let host: HTMLDivElement
let root: Root
beforeEach(() => {
  host = document.createElement('div')
  document.body.append(host)
  root = createRoot(host)
})
afterEach(() => {
  act(() => root.unmount())
  host.remove()
  clearSession()
  fetchMock.mockReset()
})

const settle = () => act(async () => void (await new Promise((r) => setTimeout(r, 20))))
async function show(el: ReactElement) {
  await act(async () => root.render(<MemoryRouter>{el}</MemoryRouter>))
  await settle()
}
/** What the poll does at each interval, without waiting for it. */
async function tick() {
  await act(async () => void window.dispatchEvent(new Event('focus')))
  await settle()
}
const chip = () => host.querySelector('a.eref__chip')
const task = () => <EntityRef code={CODE} written={`@${CODE}`} />

describe('the quick switcher', () => {
  it('reads the state of a task at each keystroke', async () => {
    await show(
      <>
        <LookupWatch workspaceId="ws-1" />
        <CommandPalette />
        {task()}
      </>,
    )
    const type = async (q: string) => {
      await act(async () => {
        const input = document.querySelector<HTMLInputElement>('.cmdk__input')!
        Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(input, q)
        input.dispatchEvent(new Event('input', { bubbles: true }))
      })
      await settle()
    }
    await act(async () => {
      document.dispatchEvent(new KeyboardEvent('keydown', { key: 'k', ctrlKey: true }))
    })
    await type(CODE)
    expect(document.querySelector('.cmdk__list')!.textContent).toContain('verify')
    server.state = 'done'
    await type('')
    await type(CODE)
    expect(document.querySelector('.cmdk__list')!.textContent).toContain('done')
    expect(document.querySelector('.cmdk__list')!.textContent).not.toContain('verify')
  })
})

describe('a chip', () => {
  it('shows a task closed elsewhere at the next move of the counter, with one request for all its copies', async () => {
    await show(
      <>
        <LookupWatch workspaceId="ws-1" />
        {task()}
        {task()}
        {task()}
        <EntityRef code={NOTE_CODE} written={`@${NOTE_CODE}`} />
      </>,
    )
    expect(server.lookups.sort()).toEqual([CODE, NOTE_CODE])
    expect(chip()!.textContent).toContain('verify')

    // A tick with nothing moved asks for no lookup.
    await tick()
    expect(server.lookups).toHaveLength(2)

    server.state = 'done'
    server.changes = 1
    await tick()
    expect([...host.querySelectorAll('a.eref__chip')].map((a) => a.textContent)).toEqual([
      expect.stringContaining('done'),
      expect.stringContaining('done'),
      expect.stringContaining('done'),
      expect.stringContaining('The note'),
    ])
    // The task once more, whatever the number of its chips; the note not.
    expect(server.lookups.filter((c) => c === CODE)).toHaveLength(2)
    expect(server.lookups.filter((c) => c === NOTE_CODE)).toHaveLength(1)
  })

  it('shows at once a task this tab moves', async () => {
    await show(
      <>
        <LookupWatch workspaceId="ws-1" />
        {task()}
      </>,
    )
    await act(async () => {
      await api.POST('/tasks/{task_id}/state', {
        params: { header: workspaceHeader(), path: { task_id: TASK } },
        body: { state_id: 's', expected_version: 1 } as never,
      })
    })
    await settle()
    expect(chip()!.textContent).toContain('done')
  })

  it('keeps what it shows while it asks again, and when the question fails', async () => {
    await show(
      <>
        <LookupWatch workspaceId="ws-1" />
        {task()}
      </>,
    )
    server.changes = 1
    server.down = true
    await tick()
    expect(server.lookups).toHaveLength(2)
    expect(chip()!.textContent).toContain('The task')
  })

  it('asks again when it comes back after no one was watching', async () => {
    const page = (el: ReactElement | null) => (
      <>
        <LookupWatch workspaceId="ws-1" />
        {el}
      </>
    )
    await show(page(task()))
    await show(page(null))
    // The counter is not polled now, so this move goes unseen.
    const probes = server.probes
    server.state = 'done'
    server.changes = 1
    await tick()
    expect(server.probes).toBe(probes)
    await show(page(task()))
    expect(chip()!.textContent).toContain('done')
  })
})

describe('a reference in the editor', () => {
  let view: EditorView
  afterEach(() => view.destroy())
  const mark = () => view.contentDOM.querySelector(`[data-entity-prefix="${CODE}"]`)!.className

  async function open(doc: string) {
    await show(<LookupWatch workspaceId="ws-1" />)
    view = new EditorView({
      parent: host,
      state: EditorState.create({
        doc,
        extensions: markdownSourceExtensions({ src: doc, onChange: () => {}, mode: 'source' }),
      }),
    })
    await settle()
  }

  it('is drawn closed at the next move of the counter', async () => {
    await open(`see @${CODE} and @${CODE} here`)
    expect(mark()).toContain('entity-ref--resolved')
    expect(mark()).not.toContain('entity-ref--closed')
    server.state = 'done'
    server.changes = 1
    await tick()
    expect(mark()).toContain('entity-ref--closed')
    expect(server.lookups).toEqual([CODE, CODE])
  })

  // Seen failing on 983e654b: an answer already in the cache was dispatched
  // from inside the update that asked for it, which the view refuses, and the
  // reference stayed pending.
  it('written when its answer is already known is drawn as resolved', async () => {
    await open('see ')
    await act(async () => {
      root.render(
        <MemoryRouter>
          <LookupWatch workspaceId="ws-1" />
          {task()}
        </MemoryRouter>,
      )
    })
    await settle()
    await act(async () => view.dispatch({ changes: { from: 4, insert: `@${CODE} ` } }))
    await settle()
    expect(mark()).toContain('entity-ref--resolved')
    expect(server.lookups).toEqual([CODE])
  })
})
