import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { EditorState } from '@codemirror/state'
import { EditorView } from '@codemirror/view'
import { forceParsing } from '@codemirror/language'
import { ImageViewer, ViewableImage } from './ImageViewer'
import { markdownSourceExtensions } from '../lib/markdownSource/extensions'
import '../i18n'

// The viewer's behaviour that does not need a real layout: what opens it
// and what does not, the keyboard, the downloads, and the editor's rule
// that a click on a widget reveals its source while the viewer's own
// button does not. Gestures against real geometry (wheel, drag, fit) are
// in the browser suite, e2e/image-viewer.spec.ts.

// React 19 only flushes `act` when told it runs in a test environment.
;(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true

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
  document.body.innerHTML = ''
})

function dialog(): HTMLElement | null {
  return document.querySelector('[role=dialog]')
}

function scaleLabel(): string {
  return document.querySelector('.viewer__scale')?.textContent ?? ''
}

/** A key pressed where a person presses it: on whatever has focus inside
 *  the dialog (the stage, when it opens), so it travels the same path as in
 *  a browser, through React's listener on the portal's container, before
 *  the document. Dispatching on `document` directly skipped that path and
 *  let a boundary that swallowed keydown pass this suite while Escape was
 *  dead in the browser (found by e2e/image-viewer.spec.ts). */
function key(k: string): void {
  const target = document.activeElement ?? document.body
  act(() => {
    target.dispatchEvent(new KeyboardEvent('keydown', { key: k, bubbles: true }))
  })
}

describe('ImageViewer', () => {
  it('zooms from the keyboard and from its buttons, which are named', () => {
    act(() => root.render(<ImageViewer src="data:," title="d" downloads={[]} onClose={() => {}} />))
    expect(scaleLabel()).toBe('100%')
    key('+')
    expect(scaleLabel()).toBe('125%')
    key('-')
    key('-')
    expect(scaleLabel()).toBe('80%')
    const zoomIn = document.querySelector('button[aria-label="Zoom in"]') as HTMLButtonElement
    expect(zoomIn).not.toBeNull()
    act(() => zoomIn.click())
    expect(scaleLabel()).toBe('100%')
  })

  it('runs a download and shows its failure instead of swallowing it', async () => {
    const ok = vi.fn()
    const bad = vi.fn(() => Promise.reject(new Error('canvas tainted')))
    act(() =>
      root.render(
        <ImageViewer
          src="data:,"
          title="d"
          downloads={[
            { label: 'SVG', run: ok },
            { label: 'PNG', run: bad },
          ]}
          onClose={() => {}}
        />,
      ),
    )
    const buttons = [...document.querySelectorAll('.viewer__tools button')] as HTMLButtonElement[]
    const svg = buttons.find((b) => b.textContent?.includes('SVG'))!
    const png = buttons.find((b) => b.textContent?.includes('PNG'))!
    act(() => svg.click())
    expect(ok).toHaveBeenCalledOnce()
    await act(async () => png.click())
    expect(document.querySelector('[role=alert]')?.textContent).toContain('canvas tainted')
  })

  it('closes on Escape', () => {
    const onClose = vi.fn()
    act(() => root.render(<ImageViewer src="data:," title="d" downloads={[]} onClose={onClose} />))
    key('Escape')
    expect(onClose).toHaveBeenCalled()
  })
})

describe('ViewableImage', () => {
  it('opens the viewer on a click in the read view', () => {
    act(() => root.render(<ViewableImage url="data:," alt="a.png" openOnClick />))
    expect(dialog()).toBeNull()
    act(() => (host.querySelector('img.md-img') as HTMLImageElement).click())
    expect(dialog()).not.toBeNull()
  })

  it('leaves a click on the image alone in the editor, where only the button opens it', () => {
    act(() => root.render(<ViewableImage url="data:," alt="a.png" openOnClick={false} />))
    act(() => (host.querySelector('img.md-img') as HTMLImageElement).click())
    expect(dialog()).toBeNull()
    act(() => (host.querySelector('[data-viewer-trigger]') as HTMLButtonElement).click())
    expect(dialog()).not.toBeNull()
  })

  it('follows the link an image sits in rather than opening over it', () => {
    act(() =>
      root.render(
        <a href="#somewhere">
          <ViewableImage url="data:," alt="a.png" openOnClick />
        </a>,
      ),
    )
    act(() => (host.querySelector('img.md-img') as HTMLImageElement).click())
    expect(dialog()).toBeNull()
  })

  it('keeps clicks inside the viewer from reaching the link around the image', () => {
    // Observed failing with the viewer's event boundary disabled: the
    // zoom-in click bubbled through the portal to the link's handler.
    const onLink = vi.fn((e: React.MouseEvent) => e.preventDefault())
    act(() =>
      root.render(
        <a href="#somewhere" onClick={onLink}>
          <ViewableImage url="data:," alt="a.png" openOnClick={false} />
        </a>,
      ),
    )
    act(() => (host.querySelector('[data-viewer-trigger]') as HTMLButtonElement).click())
    expect(dialog()).not.toBeNull()
    const zoomIn = document.querySelector('button[aria-label="Zoom in"]') as HTMLButtonElement
    act(() => zoomIn.click())
    expect(onLink).not.toHaveBeenCalled()
  })
})

describe('the editor image widget', () => {
  it('reveals its source on a press, but not on a press of the viewer button', async () => {
    // Observed failing with the data-viewer-trigger check removed from
    // revealOnClick (widgets.ts): the press on the button was prevented and
    // moved the caret into the embed.
    const src = 'prima\n\n![grafico](https://example.test/a.png)\n\ndopo\n'
    let view!: EditorView
    // The widget's React root renders on its own schedule, hence the wait
    // inside act.
    await act(async () => {
      view = new EditorView({
        state: EditorState.create({
          doc: src,
          extensions: markdownSourceExtensions({ src, onChange: () => {} }),
        }),
      })
      forceParsing(view, src.length, 5_000)
      document.body.append(view.dom)
      view.dispatch({ selection: { anchor: 0 } })
      await new Promise((r) => setTimeout(r, 0))
    })
    try {
      const trigger = view.contentDOM.querySelector('[data-viewer-trigger]') as HTMLElement
      expect(trigger).not.toBeNull()

      const onButton = new MouseEvent('mousedown', { bubbles: true, cancelable: true, button: 0 })
      trigger.dispatchEvent(onButton)
      expect(onButton.defaultPrevented).toBe(false)
      expect(view.state.selection.main.head).toBe(0)
      expect(view.contentDOM.querySelector('.cm-md-widget-inline')).not.toBeNull()

      // The rest of the widget keeps the editor's rule: a press reveals.
      const img = view.contentDOM.querySelector('.cm-md-widget-inline img') as HTMLElement
      const onImage = new MouseEvent('mousedown', { bubbles: true, cancelable: true, button: 0 })
      await act(async () => {
        img.dispatchEvent(onImage)
        await new Promise((r) => setTimeout(r, 0))
      })
      expect(onImage.defaultPrevented).toBe(true)
      expect(view.state.selection.main.head).not.toBe(0)
    } finally {
      act(() => view.destroy())
    }
  })
})
