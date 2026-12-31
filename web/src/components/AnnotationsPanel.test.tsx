import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import type { Annotation } from '../lib/useAnnotations'
import i18n from '../i18n'

// What a reader may do to a comment is what the server allows (task
// 6e359650): Edit and Delete show only where `can_change` says the server
// accepts them, and a refused act is told on the card it concerns, not at the
// top of a panel the reader may have scrolled far from.

const authFetch = vi.fn()
vi.mock('../api/client', async (orig) => ({
  ...(await orig<typeof import('../api/client')>()),
  authFetch: (...a: unknown[]) => authFetch(...a),
}))
vi.mock('./RichEditor', () => ({
  RichEditor: ({ value, onChange }: { value: string; onChange: (v: string) => void }) => (
    <textarea aria-label="editor" value={value} onChange={(e) => onChange(e.target.value)} />
  ),
}))

import { AnnotationsPanel } from './AnnotationsPanel'

function row(over: Partial<Annotation>): Annotation {
  return {
    id: 'c1',
    doc_kind: 'task_description',
    doc_id: 'd',
    kind: 'comment',
    body: 'see 5704d925',
    status: 'open',
    version: 3,
    created_at: '2026-12-14T00:00:00Z',
    updated_at: '2026-12-14T00:00:00Z',
    can_change: true,
    ui_collapsed: false,
    ...over,
  } as Annotation
}

let host: HTMLDivElement
let root: Root

beforeEach(async () => {
  await i18n.changeLanguage('en')
  authFetch.mockReset()
  host = document.createElement('div')
  document.body.appendChild(host)
  root = createRoot(host)
  Element.prototype.scrollIntoView = vi.fn()
})

afterEach(() => {
  act(() => root.unmount())
  host.remove()
})

async function render(rows: Annotation[]) {
  await act(async () => {
    root.render(
      <AnnotationsPanel
        docKind="task_description"
        docId="d"
        rows={rows}
        reload={async () => {}}
        loadError=""
      />,
    )
  })
}

const buttons = (name: string) =>
  [...host.querySelectorAll('button')].filter((b) => b.textContent?.trim() === name)

describe('AnnotationsPanel rights and refusals', () => {
  it('offers Edit and Delete only on a comment the reader may change', async () => {
    await render([
      row({ id: 'mine', can_change: true }),
      row({ id: 'theirs', can_change: false, body: 'an agent wrote this' }),
    ])
    const cards = [...host.querySelectorAll('li.anno')]
    expect(cards).toHaveLength(2)
    const has = (li: Element, name: string) =>
      [...li.querySelectorAll('button')].some(
        (b) => b.textContent?.trim() === name || b.getAttribute('aria-label') === name,
      )
    expect(has(cards[0], 'Edit') && has(cards[0], 'Delete')).toBe(true)
    expect(has(cards[1], 'Edit') || has(cards[1], 'Delete')).toBe(false)
  })

  it('says on the card why a save was refused, and keeps the editor open', async () => {
    authFetch.mockResolvedValue(
      new Response(
        JSON.stringify({ code: 'rbac.role_insufficient', detail: 'Your role is user; this needs admin.' }),
        { status: 403, headers: { 'Content-Type': 'application/json' } },
      ),
    )
    await render([row({ id: 'top' }), row({ id: 'far', body: 'far down' })])
    const far = host.querySelectorAll('li.anno')[1]
    await act(async () => {
      ;[...far.querySelectorAll('button')].find((b) => b.textContent?.trim() === 'Edit')!.click()
    })
    await act(async () => {
      buttons('Save')[0].click()
    })
    const alert = far.querySelector('[role="alert"]')
    expect(alert?.textContent).toBe('Your role is user; this needs admin.')
    expect(far.querySelector('textarea[aria-label="editor"]')).not.toBeNull()
    expect(host.querySelectorAll('[role="alert"]')).toHaveLength(1)
    expect(Element.prototype.scrollIntoView).toHaveBeenCalled()
  })

  it('keeps optional anchor and assign fields collapsed behind composer pills', async () => {
    await render([])
    expect(host.querySelector('input[placeholder*="Anchor"]')).toBeNull()
    expect(host.querySelector('.anno-pop__assign')).toBeNull()

    await act(async () => {
      buttons('Anchor passage')[0].click()
    })
    expect(host.querySelector('input[placeholder*="Anchor"]')).not.toBeNull()

    await act(async () => {
      buttons('Assign')[0].click()
    })
    expect(host.querySelector('.anno-pop__assign')).not.toBeNull()
  })
})
