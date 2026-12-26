// An appointment is a task, so the person who makes one is told what it
// resembles like anywhere else (docs/adr/0136).
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { MemoryRouter } from 'react-router-dom'
import i18n from '../i18n'

const post = vi.fn()
vi.mock('../api/client', () => ({
  api: { GET: vi.fn(async () => ({ data: [] })), POST: (...a: unknown[]) => post(...a) },
  errMessage: (e: unknown) => String(e),
  workspaceHeader: () => ({}),
}))
vi.mock('../auth/useSession', () => ({ useSession: () => ({ workspaceId: 'w' }) }))

import { EventsRoute } from './EventsRoute'

let host: HTMLDivElement
let root: Root

beforeEach(async () => {
  await i18n.changeLanguage('en')
  host = document.createElement('div')
  document.body.appendChild(host)
  root = createRoot(host)
  await act(async () => {
    root.render(
      <MemoryRouter>
        <EventsRoute />
      </MemoryRouter>,
    )
  })
})

afterEach(() => {
  act(() => root.unmount())
  host.remove()
})

function type(el: HTMLInputElement, value: string): void {
  Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(el, value)
  el.dispatchEvent(new Event('input', { bubbles: true }))
}

async function add(title: string): Promise<void> {
  const field = host.querySelector<HTMLInputElement>(
    `input[placeholder="${i18n.t('events.evTitle')}"]`,
  )!
  const form = field.closest('form')!
  const [start, end] = form.querySelectorAll<HTMLInputElement>('input[type="datetime-local"]')
  await act(async () => {
    type(field, title)
    type(start, '2026-12-28T10:00')
    type(end, '2026-12-28T11:00')
  })
  await act(async () => {
    form.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }))
  })
}

it('says beside the form which existing one the new appointment resembles', async () => {
  const near = { id: 'e1', title: 'Heron count', state: 'todo' }
  post.mockResolvedValueOnce({ data: { id: 'n1', similar_existing: [near] } })
  await add('Heron counts')
  expect(host.querySelector('.similar a')?.getAttribute('href')).toBe('/tasks/e1')
  expect(host.querySelector('.similar a')?.textContent).toBe('Heron count')

  // The next one resembles nothing: what was said of the first goes.
  post.mockResolvedValueOnce({ data: { id: 'n2', similar_existing: [] } })
  await add('Buy bread')
  expect(host.querySelector('.similar__box')).toBeNull()
})
