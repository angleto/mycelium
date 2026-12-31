import { useEffect, useId, useLayoutEffect, useRef, type ReactNode, type RefObject } from 'react'
import { createPortal } from 'react-dom'
import { useTranslation } from 'react-i18next'

// The house modal contract, as a component instead of a convention.
//
// `.modal__backdrop[role=dialog]` + `.modal__panel` + `.modal__head` was
// already the shape every dialog here follows, but the BEHAVIOUR around it
// is written out again at each one, and the copies do not agree: five of
// them close on a bare backdrop `onClick`, so selecting text inside the
// panel and releasing outside discards what you typed, and none of those
// five handles Escape or puts focus inside the dialog at all.
//
// The version that got it right is ConfirmDialog's, and this is it, lifted
// out so the preview dialog does not become a seventh copy of the same
// behaviour. The remaining five are a migration of their own, not
// something to do while passing.
//
// What this owns: the backdrop, the two dismissal paths that are easy to
// get wrong, the labelled panel and its head. What the caller owns: the
// body, the foot, and where focus lands — a confirmation puts it on the
// safe control and a read-only preview on the close button, and nothing
// here can choose between those.
/** The dialogs mounted now, in the order they opened. */
const open: object[] = []

export function ModalShell({
  title,
  headExtra,
  panelClassName,
  initialFocus,
  onClose,
  onCloseAll,
  children,
}: {
  title: ReactNode
  /** Rendered in the head, between the title and the close button. */
  headExtra?: ReactNode
  /** Added to `.modal__panel` (e.g. `modal__panel--narrow`). */
  panelClassName?: string
  /** Takes focus when the dialog opens. Falls back to the close button,
   *  which is always safe: it is the one control that destroys nothing. */
  initialFocus?: RefObject<HTMLElement | null>
  onClose: () => void
  /** When multiple dialogs are stacked, closes every open dialog at once. */
  onCloseAll?: () => void
  children: ReactNode
}) {
  const { t } = useTranslation()
  const titleId = useId()
  const closeRef = useRef<HTMLButtonElement | null>(null)
  // A backdrop click closes — but only when the press STARTED there.
  // Selecting text inside the panel and releasing outside it would
  // otherwise discard what the user just typed.
  const downOnBackdrop = useRef(false)

  // Escape closes. `stopPropagation` matters: AppShell listens for Escape
  // at the window to close the mobile drawer, and the command palette does
  // the same — without it, dismissing this dialog on a phone would also
  // collapse the sidebar underneath.
  // Escape closes the dialog on TOP only. Dialogs open over each other (a
  // chip inside a peeked task peeks another one), every one of them listens
  // on the document, and stopPropagation does not stop the other listeners
  // on the same node: without the stack one Escape closed them all.
  //
  // Both are layout effects, which run before the browser paints the dialog: a
  // passive one runs some time after, and an Escape pressed in between, on a
  // dialog that is on screen, went nowhere and the dialog stayed (task
  // f1b33203).
  const self = useRef({})
  useLayoutEffect(() => {
    const me = self.current
    open.push(me)
    return () => {
      const i = open.indexOf(me)
      if (i >= 0) open.splice(i, 1)
    }
  }, [])
  useLayoutEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== 'Escape') return
      // Something inside already closed on it: a popover, a menu, the
      // editor's own completion. Those listen in the capture phase and mark
      // the key as handled, so one Escape closes one thing.
      if (e.defaultPrevented) return
      if (open[open.length - 1] !== self.current) return
      e.stopPropagation()
      onClose()
    }
    document.addEventListener('keydown', onKey)
    return () => document.removeEventListener('keydown', onKey)
  }, [onClose])

  // On open, once. A child's ref is assigned before a parent's effect runs,
  // so the caller's choice is already there to be honoured; re-running this
  // would steal focus back from wherever the user has since moved it, which
  // is why the ref, not the prop, is what the effect reads.
  const focusRef = useRef(initialFocus)
  useEffect(() => {
    // The quick switcher opens over every dialog, so one that mounts under
    // it leaves the focus where the person types: a task's window loads
    // after its address changes, and a Cmd+K pressed in between lost what
    // was typed into it.
    if (document.activeElement?.closest('.cmdk')) return
    const wanted = focusRef.current?.current
    if (wanted) wanted.focus()
    else closeRef.current?.focus()
  }, [])

  // Rendered at the document root, not where the caller sits. A dialog
  // mounted inside a list row inherits the row's typography -- the task
  // row's status cluster is ``white-space: nowrap``, so every line of the
  // task opened over it refused to wrap, the title first -- and sits inside
  // the row's draggable card, where selecting text in the dialog could
  // start dragging the card under it. React events still bubble through
  // the component tree, which is what the callers' handlers expect.
  return createPortal(
    <div
      // eslint-disable-next-line no-restricted-syntax -- the one place that draws it
      className="modal__backdrop"
      role="dialog"
      aria-modal="true"
      aria-labelledby={titleId}
      onMouseDown={(e) => {
        downOnBackdrop.current = e.target === e.currentTarget
      }}
      onMouseUp={(e) => {
        if (downOnBackdrop.current && e.target === e.currentTarget) onClose()
        downOnBackdrop.current = false
      }}
    >
      <div className={panelClassName ? `modal__panel ${panelClassName}` : 'modal__panel'}>
        <div className="modal__head">
          <strong id={titleId}>{title}</strong>
          {headExtra}
          <span className="modal__sp" />
          {onCloseAll && (
            <button
              type="button"
              className="btn--ghost btn--sm modal__close-all"
              aria-label={t('common.closeAll')}
              title={t('common.closeAll')}
              onClick={onCloseAll}
            >
              <svg
                width="13"
                height="13"
                viewBox="0 0 16 16"
                fill="none"
                stroke="currentColor"
                strokeWidth="1.75"
                strokeLinecap="round"
                strokeLinejoin="round"
                aria-hidden="true"
              >
                <path d="M3 5L9 11M9 5L3 11" />
                <path d="M7.5 3.5L13 9M13 3.5L7.5 9" opacity="0.6" />
              </svg>
            </button>
          )}
          <button
            ref={closeRef}
            type="button"
            className="btn--ghost btn--sm"
            aria-label={t('common.close')}
            onClick={onClose}
          >
            ✕
          </button>
        </div>
        {children}
      </div>
    </div>
  ,
    document.body,
  )
}
