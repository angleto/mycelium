import { afterEach, beforeEach, describe, expect, it } from 'vitest'
import { act } from 'react'
import { EditorSelection, EditorState } from '@codemirror/state'
import { EditorView } from '@codemirror/view'
import { forceParsing } from '@codemirror/language'
import { cursorCharLeft, cursorCharRight, deleteCharBackward } from '@codemirror/commands'
import { markdownSourceExtensions } from './extensions'
import type { MarkdownMode } from './mode'
import { _clearCacheForTest, _seedCacheForTest, referenceLookup } from '../prefixLookup'

// The visual editor's chip (task dd291bc6): a resolved reference reads as a
// name, steps as one character, deletes as one, and gives its source back
// when it is selected. The document never changes because of it.

const TASK_ID = '91cf6aaa-0000-4000-8000-000000000001'
const views: EditorView[] = []

// The chip renders in its own React root, which commits after `toDOM`
// returns: opening inside `act` flushes that commit, so the assertions read
// the drawn chip without polling a clock (the first render in a worker is
// slow, and a polled wait made the suite's outcome depend on its load).
async function open(src: string, caret: number, mode: MarkdownMode = 'visual'): Promise<EditorView> {
  let view!: EditorView
  await act(async () => {
    view = make(src, caret, mode)
  })
  return view
}

function make(src: string, caret: number, mode: MarkdownMode): EditorView {
  const view = new EditorView({
    state: EditorState.create({
      doc: src,
      selection: EditorSelection.cursor(caret),
      extensions: markdownSourceExtensions({ src, mode, onChange: () => {} }),
    }),
    parent: document.body,
  })
  forceParsing(view, src.length, 5_000)
  views.push(view)
  return view
}

const chipIn = (view: EditorView) => view.contentDOM.querySelector('.cm-md-entity-ref')

beforeEach(() => {
  _clearCacheForTest()
  _seedCacheForTest(
    '91cf6aaa',
    {
      prefix: '91cf6aaa',
      matches: [
        {
          kind: 'task',
          id: TASK_ID,
          title: 'Roadmap',
          state_name: 'todo',
          is_terminal: false,
          is_archived: false,
          is_deleted: false,
          route_url: `/tasks/${TASK_ID}`,
        },
      ],
    },
    referenceLookup(null),
  )
})

afterEach(() => {
  while (views.length) views.pop()?.destroy()
  _clearCacheForTest()
})

const SRC = 'vedi @91cf6aaa ora\n'
const AT = 5
const END = AT + '@91cf6aaa'.length

describe('the visual editor draws a resolved reference as the chip', () => {
  it('in place of its source, without touching the document', async () => {
    const view = await open(SRC, 0)
    expect(chipIn(view)?.textContent).toContain('Roadmap')
    expect(view.contentDOM.textContent).not.toContain('@91cf6aaa')
    expect(view.state.sliceDoc()).toBe(SRC)
  })

  it('which the caret steps over as one character, both ways', async () => {
    const view = await open(SRC, AT)
    expect(chipIn(view)).not.toBeNull()
    cursorCharRight(view)
    expect(view.state.selection.main.head).toBe(END)
    cursorCharLeft(view)
    expect(view.state.selection.main.head).toBe(AT)
    // A caret touching its edge does not open it.
    expect(chipIn(view)).not.toBeNull()
  })

  it('and Backspace deletes whole', async () => {
    const view = await open(SRC, END)
    expect(chipIn(view)).not.toBeNull()
    deleteCharBackward(view)
    expect(view.state.sliceDoc()).toBe('vedi  ora\n')
  })

  it('a selection across it gives its source back', async () => {
    const view = await open(SRC, 0)
    expect(chipIn(view)).not.toBeNull()
    view.dispatch({ selection: EditorSelection.range(AT, END) })
    expect(chipIn(view)).toBeNull()
    expect(view.contentDOM.textContent).toContain('@91cf6aaa')
  })

  it('a caret put inside it, by a click or a search, gives its source back', async () => {
    const view = await open(SRC, 0)
    expect(chipIn(view)).not.toBeNull()
    view.dispatch({ selection: EditorSelection.cursor(AT + 3) })
    expect(chipIn(view)).toBeNull()
    expect(view.contentDOM.textContent).toContain('@91cf6aaa')
  })

  it('a reference that names nothing stays editable text', async () => {
    _seedCacheForTest('deadbeef', { prefix: 'deadbeef', matches: [] }, referenceLookup(null))
    const view = await open('vedi @deadbeef ora\n', 5)
    expect(chipIn(view)).toBeNull()
    cursorCharRight(view)
    expect(view.state.selection.main.head).toBe(6)
  })

  it('source mode shows every character, and no chip', async () => {
    const view = await open(SRC, 0, 'source')
    expect(chipIn(view)).toBeNull()
    expect(view.contentDOM.textContent).toContain('@91cf6aaa')
  })
})

describe('a press on the chip edits it, it never navigates', () => {
  // Angelo, 6 Dec 2026: a click on a chip opened the task and left no way to
  // edit the reference. In the editor the reference is something being
  // written; opening it is the bar's eye and arrow.
  function press(view: EditorView): MouseEvent {
    const label = view.contentDOM.querySelector('.cm-md-entity-ref .chip__label') as HTMLElement
    const ev = new MouseEvent('mousedown', { bubbles: true, cancelable: true, button: 0 })
    label.dispatchEvent(ev)
    return ev
  }

  it('opens its source with the caret at its end, and the document stays', async () => {
    const view = await open(SRC, 0)
    expect(chipIn(view)).not.toBeNull()
    const ev = press(view)
    expect(ev.defaultPrevented).toBe(true)
    expect(chipIn(view)).toBeNull()
    expect(view.contentDOM.textContent).toContain('@91cf6aaa')
    expect(view.state.selection.main.head).toBe(END)
    expect(view.state.sliceDoc()).toBe(SRC)
  })

  it('stays open while it is edited, and closes when the caret leaves', async () => {
    const view = await open(SRC, 0)
    press(view)
    // Backspace at its end edits the code rather than deleting the chip.
    deleteCharBackward(view)
    expect(view.state.sliceDoc()).toBe(SRC.replace('@91cf6aaa', '@91cf6aa'))
    view.dispatch({ changes: { from: END - 1, insert: 'a' }, selection: { anchor: END } })
    expect(view.state.sliceDoc()).toBe(SRC)
    expect(chipIn(view)).toBeNull()
    view.dispatch({ selection: { anchor: 0 } })
    expect(chipIn(view)).not.toBeNull()
  })

  it('a press on the bar is the bar’s, not the editor’s', async () => {
    const view = await open(SRC, 0)
    const copy = view.contentDOM.querySelector('.cm-md-entity-ref .eref__bar button') as HTMLElement
    copy.dispatchEvent(new MouseEvent('mousedown', { bubbles: true, cancelable: true, button: 0 }))
    expect(chipIn(view)).not.toBeNull()
    expect(view.state.selection.main.head).toBe(0)
  })

  it('in the editor the chip is no link', async () => {
    const view = await open(SRC, 0)
    const c = chipIn(view)?.querySelector('.eref__chip') as HTMLElement
    expect(c.tagName).toBe('SPAN')
    expect(c.hasAttribute('href')).toBe(false)
  })
})
