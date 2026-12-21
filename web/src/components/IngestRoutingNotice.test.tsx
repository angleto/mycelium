// What a note says about the connector's routing decision (docs/adr/0107),
// and which single move it offers: back to the fallback for a routed note,
// on to the suggestion for a kept one, nothing once the note is already there.

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { IngestRoutingNotice } from './IngestRoutingNotice'
import i18n from '../i18n'
import type { components } from '../shared'

type Routing = components['schemas']['NoteRoutingOut']
type Project = components['schemas']['ProjectOut']

let host: HTMLDivElement
let root: Root

const PROJECTS = [
  { id: 'p-inbox', name: 'Inbox' },
  { id: 'p-phish', name: 'Phishing' },
] as unknown as Project[]

const BASE: Routing = {
  connector_id: 'c-1',
  connector_name: 'Plaud',
  state: 'routed',
  reason: 'confident',
  score: 0.71,
  margin: 0.12,
  model: 'centroid-v1',
  suggested_project_id: 'p-phish',
  fallback_project_id: 'p-inbox',
  decided_at: '2026-12-08T10:00:00Z',
}

beforeEach(async () => {
  await i18n.changeLanguage('en')
  host = document.createElement('div')
  document.body.appendChild(host)
  root = createRoot(host)
})

afterEach(() => {
  act(() => root.unmount())
  host.remove()
})

function render(routing: Routing, current: string | null, onMove = vi.fn()) {
  act(() => {
    root.render(
      <IngestRoutingNotice
        routing={routing}
        projects={PROJECTS}
        currentProjectId={current}
        onMove={onMove}
      />,
    )
  })
  return onMove
}

describe('IngestRoutingNotice', () => {
  it('offers to move a routed note back to where it arrived', () => {
    const onMove = render(BASE, 'p-phish')
    expect(host.textContent).toContain('moved this note from Inbox to Phishing')
    expect(host.textContent).toContain('score 0.71, lead 0.12, centroid-v1')
    const btn = host.querySelector('button')
    expect(btn?.textContent).toBe('Move back to Inbox')
    act(() => btn?.click())
    expect(onMove).toHaveBeenCalledWith('p-inbox')
  })

  it('offers the suggestion of a kept note', () => {
    const onMove = render(
      { ...BASE, state: 'kept', reason: 'not_allowed' },
      'p-inbox',
    )
    expect(host.textContent).toContain('left this note in Inbox')
    expect(host.textContent).toContain('Suggested project: Phishing.')
    const btn = host.querySelector('button')
    expect(btn?.textContent).toBe('Move to Phishing')
    act(() => btn?.click())
    expect(onMove).toHaveBeenCalledWith('p-phish')
  })

  it('offers nothing once the note is where the move would put it', () => {
    render(BASE, 'p-inbox')
    expect(host.querySelector('button')).toBeNull()
    render({ ...BASE, state: 'kept', reason: 'below_threshold' }, 'p-phish')
    expect(host.querySelector('button')).toBeNull()
  })

  it('offers nothing while pending or for a note it did not route', () => {
    render({ ...BASE, state: 'pending', reason: null, score: null, margin: null }, 'p-inbox')
    expect(host.textContent).toContain('has not decided')
    expect(host.querySelector('button')).toBeNull()
    render({ ...BASE, state: 'skipped', reason: 'placed_by_person' }, 'p-inbox')
    expect(host.textContent).toContain('somebody had already moved it')
    expect(host.querySelector('button')).toBeNull()
  })

  it('a routed note from a connector with no default goes back to no project', () => {
    const onMove = render({ ...BASE, fallback_project_id: null }, 'p-phish')
    const btn = host.querySelector('button')
    expect(btn?.textContent).toBe('Move back to no project')
    act(() => btn?.click())
    expect(onMove).toHaveBeenCalledWith(null)
  })
})
