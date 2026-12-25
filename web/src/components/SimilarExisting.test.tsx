// What a person sees after creating something near what exists
// (task afcfc1b2, docs/adr/0136).
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, beforeEach, describe, expect, it } from 'vitest'
import '../i18n'
import { dismissSimilar, rememberSimilar } from '../lib/similar'
import { SimilarExisting } from './SimilarExisting'

const NEAR = { id: 'afcfc1b2-3c70-4507-8b42-c6a73d2cda0e', title: 'Heron count drops', state: 'done' }

let host: HTMLDivElement
let root: Root

function show(kind: 'task' | 'note', id: string | null) {
  act(() =>
    root.render(
      <MemoryRouter>
        <SimilarExisting kind={kind} id={id} />
      </MemoryRouter>,
    ),
  )
}

beforeEach(() => {
  host = document.body.appendChild(document.createElement('div'))
  root = createRoot(host)
})
afterEach(() => {
  act(() => root.unmount())
  host.remove()
  dismissSimilar('new')
})

describe('SimilarExisting', () => {
  it('names each near item with a link that opens it, and its state', () => {
    rememberSimilar('new', [NEAR])
    show('task', 'new')
    const link = host.querySelector('a')
    expect(link?.getAttribute('href')).toBe(`/tasks/${NEAR.id}`)
    expect(link?.textContent).toBe(NEAR.title)
    expect(host.textContent).toContain('done')
  })

  it('says it where the item is already on screen when the answer comes', () => {
    show('note', 'new')
    const region = host.querySelector('[role="status"]')
    expect(region?.textContent).toBe('')
    act(() => rememberSimilar('new', [{ ...NEAR, state: null }]))
    expect(host.querySelector('[role="status"]')).toBe(region)
    expect(region?.querySelector('a')?.getAttribute('href')).toBe(`/notes/${NEAR.id}`)
  })

  it('goes away when dismissed, and stays away', () => {
    rememberSimilar('new', [NEAR])
    show('task', 'new')
    act(() => host.querySelector('button')?.click())
    expect(host.querySelector('a')).toBeNull()
    show('task', null)
    show('task', 'new')
    expect(host.querySelector('a')).toBeNull()
  })

  it.each([[[]], [null]])('says nothing when nothing is near (%j)', (similar) => {
    rememberSimilar('new', similar)
    show('task', 'new')
    expect(host.textContent).toBe('')
  })

  it('says nothing beside another item', () => {
    rememberSimilar('new', [NEAR])
    show('task', 'other')
    expect(host.textContent).toBe('')
  })
})
