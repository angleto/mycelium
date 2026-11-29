import { useCallback, useEffect, useRef, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { ModalShell } from './ModalShell'
import {
  actualSizeView,
  fitView,
  panBy,
  wheelFactor,
  zoomAt,
  ZOOM_STEP,
  type Size,
  type View,
} from '../lib/panZoom'
import { downloadUrl, sanitizeFilename } from '../lib/downloadFile'

// The one place an image or a diagram is looked at closely: zoom, pan, fit,
// download. Shared by the diagrams and images in a note or task body (read
// view and editor) and by the Attachments panel, so there is one viewer
// with one set of gestures rather than one per place an image can appear.
//
// The content is always an <img>: a diagram arrives as its standalone SVG
// (lib/diagramExport), an image as the object URL it was already shown
// from. One element type means one notion of natural size and one
// transform, and an SVG inside an <img> runs no script and reaches no
// styles of the page, which matters because a diagram is authored content.
//
// Pan and zoom are a CSS transform on that <img>, driven by pointer events
// on the stage around it. The math is lib/panZoom; this file only routes
// input to it.

export interface ViewerDownload {
  /** The button's visible text, e.g. "SVG", "PNG", "Download". */
  label: string
  run: () => void | Promise<void>
}

export function ImageViewer({
  src,
  title,
  downloads,
  onClose,
}: {
  src: string
  title: string
  downloads: ViewerDownload[]
  onClose: () => void
}) {
  const { t } = useTranslation()
  const stageRef = useRef<HTMLDivElement | null>(null)
  const [natural, setNatural] = useState<Size | null>(null)
  const [view, setView] = useState<View>({ scale: 1, x: 0, y: 0 })
  const [failed, setFailed] = useState<string | null>(null)
  const [loadError, setLoadError] = useState(false)

  const viewport = useCallback((): Size => {
    const el = stageRef.current
    return el ? { w: el.clientWidth, h: el.clientHeight } : { w: 0, h: 0 }
  }, [])

  const fit = useCallback(() => {
    if (natural) setView(fitView(natural, viewport()))
  }, [natural, viewport])

  const zoomCentre = useCallback(
    (factor: number) => {
      const v = viewport()
      setView((cur) => zoomAt(cur, factor, v.w / 2, v.h / 2))
    },
    [viewport],
  )

  // Fit again when the stage changes size (window resized, phone rotated)
  // only while the user has not taken over the view: refitting a view they
  // zoomed into would throw their place away.
  const touched = useRef(false)
  useEffect(() => {
    const el = stageRef.current
    if (!el || !natural) return
    const ro = new ResizeObserver(() => {
      if (!touched.current) setView(fitView(natural, viewport()))
    })
    ro.observe(el)
    return () => ro.disconnect()
  }, [natural, viewport])

  // The wheel listener is attached natively because React registers wheel
  // handlers as passive, and a passive listener cannot preventDefault: the
  // page behind the dialog would scroll (or the browser zoom the page, on
  // a trackpad pinch, which arrives as ctrl+wheel) instead of the image.
  useEffect(() => {
    const el = stageRef.current
    if (!el) return
    const onWheel = (e: WheelEvent) => {
      e.preventDefault()
      touched.current = true
      const r = el.getBoundingClientRect()
      const f = wheelFactor(e.deltaY, e.deltaMode)
      setView((cur) => zoomAt(cur, f, e.clientX - r.left, e.clientY - r.top))
    }
    el.addEventListener('wheel', onWheel, { passive: false })
    return () => el.removeEventListener('wheel', onWheel)
  }, [])

  // Keyboard, at the document like ModalShell's Escape, so it works with
  // focus on a toolbar button as well as on the stage.
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.ctrlKey || e.metaKey || e.altKey) return
      const v = viewport()
      const step = Math.max(40, Math.min(v.w, v.h) * 0.1)
      let next: ((cur: View) => View) | null = null
      switch (e.key) {
        case '+':
        case '=':
          next = (cur) => zoomAt(cur, ZOOM_STEP, v.w / 2, v.h / 2)
          break
        case '-':
          next = (cur) => zoomAt(cur, 1 / ZOOM_STEP, v.w / 2, v.h / 2)
          break
        case 'ArrowLeft':
          next = (cur) => panBy(cur, step, 0)
          break
        case 'ArrowRight':
          next = (cur) => panBy(cur, -step, 0)
          break
        case 'ArrowUp':
          next = (cur) => panBy(cur, 0, step)
          break
        case 'ArrowDown':
          next = (cur) => panBy(cur, 0, -step)
          break
        case '0':
          if (natural) next = () => fitView(natural, v)
          break
        case '1':
          if (natural) next = () => actualSizeView(natural, v)
          break
      }
      if (!next) return
      e.preventDefault()
      touched.current = true
      setView(next)
    }
    document.addEventListener('keydown', onKey)
    return () => document.removeEventListener('keydown', onKey)
  }, [natural, viewport])

  // Pointers currently down on the stage, by id. One is a drag (pan), two
  // are a pinch (zoom around their midpoint, plus the midpoint's travel as
  // pan, which is how a pinch feels on every phone).
  const pointers = useRef(new Map<number, { x: number; y: number }>())

  function onPointerDown(e: React.PointerEvent<HTMLDivElement>) {
    if (e.pointerType === 'mouse' && e.button !== 0) return
    e.currentTarget.setPointerCapture(e.pointerId)
    pointers.current.set(e.pointerId, { x: e.clientX, y: e.clientY })
    touched.current = true
  }

  function onPointerMove(e: React.PointerEvent<HTMLDivElement>) {
    const ps = pointers.current
    const prev = ps.get(e.pointerId)
    if (!prev) return
    const r = e.currentTarget.getBoundingClientRect()
    if (ps.size === 1) {
      ps.set(e.pointerId, { x: e.clientX, y: e.clientY })
      setView((cur) => panBy(cur, e.clientX - prev.x, e.clientY - prev.y))
      return
    }
    const other = [...ps.entries()].find(([id]) => id !== e.pointerId)?.[1]
    if (!other) return
    const before = Math.hypot(prev.x - other.x, prev.y - other.y)
    const after = Math.hypot(e.clientX - other.x, e.clientY - other.y)
    ps.set(e.pointerId, { x: e.clientX, y: e.clientY })
    if (before === 0) return
    const midX = (e.clientX + other.x) / 2 - r.left
    const midY = (e.clientY + other.y) / 2 - r.top
    // Only the moving finger travelled, so the midpoint moved by half of it.
    const dx = (e.clientX - prev.x) / 2
    const dy = (e.clientY - prev.y) / 2
    setView((cur) => zoomAt(panBy(cur, dx, dy), after / before, midX, midY))
  }

  function onPointerUp(e: React.PointerEvent<HTMLDivElement>) {
    pointers.current.delete(e.pointerId)
  }

  function onDoubleClick(e: React.MouseEvent<HTMLDivElement>) {
    if (!natural) return
    touched.current = true
    const v = viewport()
    const fitted = fitView(natural, v)
    // Near the fitted scale: zoom in on the point clicked, to natural size
    // or twice the fit, whichever is larger. Anywhere else: back to fit.
    if (Math.abs(view.scale - fitted.scale) < 1e-3) {
      const r = e.currentTarget.getBoundingClientRect()
      const target = Math.max(1, fitted.scale * 2)
      setView(zoomAt(view, target / view.scale, e.clientX - r.left, e.clientY - r.top))
    } else {
      setView(fitted)
    }
  }

  async function runDownload(d: ViewerDownload) {
    setFailed(null)
    try {
      await d.run()
    } catch (err) {
      setFailed(err instanceof Error ? err.message : String(err))
    }
  }

  const toolbar = (
    <div className="viewer__tools" role="toolbar" aria-label={t('viewer.tools')}>
      <button
        type="button"
        className="btn--ghost btn--sm"
        aria-label={t('viewer.zoomOut')}
        title={t('viewer.zoomOut')}
        onClick={() => {
          touched.current = true
          zoomCentre(1 / ZOOM_STEP)
        }}
      >
        −
      </button>
      <span className="viewer__scale" aria-live="polite">
        {Math.round(view.scale * 100)}%
      </span>
      <button
        type="button"
        className="btn--ghost btn--sm"
        aria-label={t('viewer.zoomIn')}
        title={t('viewer.zoomIn')}
        onClick={() => {
          touched.current = true
          zoomCentre(ZOOM_STEP)
        }}
      >
        +
      </button>
      <button
        type="button"
        className="btn--ghost btn--sm"
        title={t('viewer.fitHint')}
        onClick={() => {
          touched.current = false
          fit()
        }}
      >
        {t('viewer.fit')}
      </button>
      <button
        type="button"
        className="btn--ghost btn--sm"
        title={t('viewer.actualSizeHint')}
        onClick={() => {
          touched.current = true
          if (natural) setView(actualSizeView(natural, viewport()))
        }}
      >
        1:1
      </button>
      {downloads.map((d) => (
        <button
          key={d.label}
          type="button"
          className="btn--sm"
          title={t('viewer.downloadAs', { format: d.label })}
          onClick={() => void runDownload(d)}
        >
          ↓ {d.label}
        </button>
      ))}
    </div>
  )

  // React events from a portal bubble through the COMPONENT tree, not the
  // DOM one, so a click inside the viewer would reach every handler around
  // the image that opened it: the in-app link an image can sit in (which
  // would navigate), a diagram's own open-on-click. The boundary stops them
  // here. It renders an empty span; the dialog itself is at the body.
  //
  // Pointer and mouse events only, never keydown. React handles a portal's
  // events with a listener on the portal's container, document.body, and
  // stopping one there stops the native event too, before it reaches the
  // document listeners that Escape and the zoom keys live on. The first
  // draft of this boundary stopped keydown too, and the viewer could not be
  // closed or zoomed from the keyboard (caught by e2e/image-viewer.spec.ts).
  const stop = (e: React.SyntheticEvent) => e.stopPropagation()
  return (
    <span
      className="viewer__boundary"
      onClick={stop}
      onMouseDown={stop}
      onMouseUp={stop}
      onPointerDown={stop}
      onDoubleClick={stop}
    >
    <ModalShell
      title={title}
      headExtra={toolbar}
      panelClassName="modal__panel--viewer"
      initialFocus={stageRef}
      onClose={onClose}
    >
      {failed && (
        <p className="err viewer__err" role="alert">
          {t('viewer.downloadFailed', { detail: failed })}
        </p>
      )}
      <div
        ref={stageRef}
        className="viewer__stage"
        tabIndex={0}
        aria-label={t('viewer.stage')}
        onPointerDown={onPointerDown}
        onPointerMove={onPointerMove}
        onPointerUp={onPointerUp}
        onPointerCancel={onPointerUp}
        onDoubleClick={onDoubleClick}
      >
        {loadError ? (
          <p className="hint viewer__msg">{t('viewer.loadFailed')}</p>
        ) : (
          <img
            src={src}
            alt={title}
            className="viewer__img"
            draggable={false}
            style={{
              transform: `translate(${view.x}px, ${view.y}px) scale(${view.scale})`,
              // Hidden until measured, so the first paint is the fitted
              // view rather than a flash of the image at natural size.
              visibility: natural ? 'visible' : 'hidden',
            }}
            onLoad={(e) => {
              const img = e.currentTarget
              const size = { w: img.naturalWidth, h: img.naturalHeight }
              setNatural(size)
              setView(fitView(size, viewport()))
            }}
            onError={() => setLoadError(true)}
          />
        )}
      </div>
      <p className="hint viewer__help">{t('viewer.help')}</p>
    </ModalShell>
    </span>
  )
}

/**
 * The corner button that opens the viewer, for the places where a click on
 * the content itself is already taken: in the editor a click on a diagram
 * or an image reveals its markdown source, and that stays what a click does.
 *
 * `data-viewer-trigger` is what the editor's reveal-on-click listener looks
 * for to leave this button's presses alone (lib/markdownSource/widgets.ts),
 * and what the PDF export strips (renderForPrint.tsx): a button has no
 * meaning on paper.
 */
export function ViewerTrigger({ onOpen }: { onOpen: () => void }) {
  const { t } = useTranslation()
  return (
    <button
      type="button"
      className="viewer-trigger btn--ghost btn--sm"
      data-viewer-trigger=""
      aria-label={t('viewer.open')}
      title={t('viewer.open')}
      onClick={(e) => {
        e.stopPropagation()
        e.preventDefault()
        onOpen()
      }}
    >
      ⤢
    </button>
  )
}

/**
 * An image in a note or task body that opens in the viewer. Used by the
 * read view (Markdown.tsx), where a click on the image opens it, and by the
 * editor's image widget (AttachmentImage.tsx), where only the corner button
 * does, for the same reason as a diagram's: a click there reveals the
 * markdown.
 *
 * A click on an image inside a link follows the link and does not open the
 * viewer: the author made it a link, and the corner button is still there.
 */
export function ViewableImage({
  url,
  alt,
  title,
  name,
  openOnClick,
}: {
  url: string
  alt: string
  title?: string
  /** The file's own name, when the reference resolved to an attachment.
   *  The download is saved under it, else under the alt text. */
  name?: string
  openOnClick: boolean
}) {
  const { t } = useTranslation()
  const [viewing, setViewing] = useState(false)
  return (
    <span className="viewable md-img-wrap">
      <img
        src={url}
        alt={alt}
        title={title}
        className={openOnClick ? 'md-img md-img--open' : 'md-img'}
        onClick={
          openOnClick
            ? (e) => {
                if ((e.target as Element).closest('a')) return
                setViewing(true)
              }
            : undefined
        }
      />
      <ViewerTrigger onOpen={() => setViewing(true)} />
      {viewing && (
        <ImageViewer
          src={url}
          title={name || alt || t('viewer.image')}
          downloads={[
            {
              label: t('viewer.original'),
              run: () => downloadUrl(url, sanitizeFilename(name || alt, 'image')),
            },
          ]}
          onClose={() => setViewing(false)}
        />
      )}
    </span>
  )
}
