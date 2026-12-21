import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { MemoryRouter } from 'react-router-dom'
import { MarkdownView } from './Markdown'
import { _clearCacheForTest, _seedCacheForTest, RESOLVE_ID } from '../lib/prefixLookup'

// The read view draws a written `@` reference (ADR-0096) as the chip of the
// entity it names, asks only the kind a typed reference names, and leaves
// everything that is not a reference as it was written.

const TASK = {
  kind: 'task' as const,
  id: '91cf6aaa-0000-4000-8000-000000000001',
  title: 'Roadmap',
  state_name: 'todo',
  is_terminal: false,
  is_archived: false,
  is_deleted: false,
  route_url: '/tasks/91cf6aaa-0000-4000-8000-000000000001',
}

let host: HTMLDivElement
let root: Root

beforeEach(() => {
  _clearCacheForTest()
  _seedCacheForTest('91cf6aaa', { prefix: '91cf6aaa', matches: [TASK] }, RESOLVE_ID)
  _seedCacheForTest(
    '91cf6aaa',
    { prefix: '91cf6aaa', matches: [] },
    { ...RESOLVE_ID, kinds: ['note'] },
  )
  _seedCacheForTest(
    '91cf6aaa',
    { prefix: '91cf6aaa', matches: [TASK] },
    { ...RESOLVE_ID, kinds: ['task'] },
  )
  host = document.createElement('div')
  document.body.append(host)
  root = createRoot(host)
})

afterEach(() => {
  act(() => root.unmount())
  host.remove()
  _clearCacheForTest()
})

function render(text: string): HTMLDivElement {
  act(() => {
    root.render(
      <MemoryRouter>
        <MarkdownView text={text} />
      </MemoryRouter>,
    )
  })
  return host
}

describe('MarkdownView reads @ references', () => {
  it('draws @<code> as the chip of the entity it names', () => {
    const a = render('Vedi @91cf6aaa, poi basta.').querySelector('a')
    expect(a?.getAttribute('href')).toBe(TASK.route_url)
    expect(a?.textContent).toContain('Roadmap')
    expect(host.textContent).toContain(', poi basta.')
  })

  it('asks a typed reference only its kind', () => {
    render('Giusto @task:91cf6aaa, sbagliato @note:91cf6aaa.')
    const anchors = Array.from(host.querySelectorAll('a.eref__chip'))
    expect(anchors.map((a) => a.getAttribute('href'))).toEqual([TASK.route_url])
    const broken = host.querySelector('.md-ref--unresolved')
    expect(broken?.textContent).toBe('@note:91cf6aaa')
  })

  it('leaves code, addresses and handles as written', () => {
    render('Codice `@91cf6aaa`, indirizzo x@91cf6aaa.com, persona @angeloleto.')
    expect(host.querySelector('a[href^="/tasks"]')).toBeNull()
    expect(host.querySelector('code')?.textContent).toBe('@91cf6aaa')
    expect(host.textContent).toContain('x@91cf6aaa.com')
    expect(host.textContent).toContain('@angeloleto')
  })

  it('reads a backticked or bare id as code and text, and asks nothing about it', () => {
    // Task 17013870 point 6: the backticked form of ADR-0038 and bare ids
    // are no references since the migration to @. The cache would resolve
    // 91cf6aaa, so a chip here would be a regression, and a lookup of a
    // commit hash is the call the acceptance forbids.
    const fetched = vi.spyOn(globalThis, 'fetch')
    render('Fatto in `91cf6aaa`, poi 91cf6aaa e il commit `8597b7ee`.')
    expect(host.querySelector('a')).toBeNull()
    expect(host.querySelector('[data-entity-prefix]')).toBeNull()
    expect(Array.from(host.querySelectorAll('code')).map((c) => c.textContent)).toEqual([
      '91cf6aaa',
      '8597b7ee',
    ])
    expect(fetched).not.toHaveBeenCalled()
    fetched.mockRestore()
  })
})
