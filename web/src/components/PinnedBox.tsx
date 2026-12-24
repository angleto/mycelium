import type { ReactNode } from 'react'
import { useTranslation } from 'react-i18next'
import { useFocus } from '../lib/focus'
import { carriesAny, type PinScope } from '../lib/focusScope'

type Row = { id: string; tags?: readonly { id: string }[] | null }

// The frame both pinned lists share (PinnedTasks on /tasks, PinnedNotes on
// /notes): the heading, the breadth icon, the count of what the breadth
// hides, and the rows. One component, so the two lists cannot come to read
// differently.
//
// The pin stays one bit per item; what is chosen here is how wide the lists
// look. Red shows only the pins that belong to the focus, yellow the whole
// client of the focus, grey every pin. The choice lives in the focus
// provider (lib/focus.tsx), one value for both lists, per workspace.
//
// A pin is a request to keep something in sight, and narrowing the list
// works against it: a pin outside the focus would simply be gone. The count
// of hidden pins is what keeps the request, and pressing it widens the
// lists to every pin.
export function PinnedBox<R extends Row>({
  titleId,
  title,
  rows,
  renderRow,
}: {
  titleId: string
  title: string
  rows: R[]
  renderRow: (row: R) => ReactNode
}) {
  const { t } = useTranslation()
  const { pinScope, pinScopes, pinScopeTagIds, setPinScope } = useFocus()
  if (rows.length === 0) return null
  const shown =
    pinScopeTagIds === null ? rows : rows.filter((r) => carriesAny(r.tags, pinScopeTagIds))
  const hidden = rows.length - shown.length
  // Literal keys, so the catalogue check sees every one of them.
  const names: Record<PinScope, string> = {
    focus: t('pins.scopeFocus'),
    client: t('pins.scopeClient'),
    all: t('pins.scopeAll'),
  }
  const inert = pinScopes.length < 2
  const next = pinScopes[(pinScopes.indexOf(pinScope) + 1) % pinScopes.length]
  return (
    <section className="recentwidget pinnedwidget" aria-labelledby={titleId}>
      <div className="recentwidget__head">
        <h2 id={titleId} className="pinnedwidget__title">
          <span aria-hidden="true">📌</span> {title}
        </h2>
        <div className="pinnedwidget__tools">
          {hidden > 0 && (
            <button
              type="button"
              className="btn--ghost btn--sm pinnedwidget__hidden"
              title={t('pins.hiddenHint')}
              onClick={() => setPinScope('all')}
            >
              {t('pins.hidden', { count: hidden })}
            </button>
          )}
          {/* aria-disabled rather than disabled: an inert icon still says,
              to a pointer and to a screen reader, why it does nothing. */}
          <button
            type="button"
            className={`btn--ghost btn--sm pinscope pinscope--${pinScope}`}
            aria-label={names[pinScope]}
            aria-disabled={inert || undefined}
            title={
              inert
                ? `${names[pinScope]}. ${t('pins.scopeInert')}`
                : `${names[pinScope]}. ${t('pins.scopeNext', { next: names[next] })}`
            }
            onClick={() => {
              if (!inert) setPinScope(next)
            }}
          >
            <PinGlyph />
          </button>
        </div>
      </div>
      <ul className="list recentlist">{shown.map(renderRow)}</ul>
    </section>
  )
}

// A pushpin drawn in currentColor, so the breadth's colour comes from the
// stylesheet's tokens. The emoji the rows use cannot be recoloured.
function PinGlyph() {
  return (
    <svg
      className="pinscope__glyph"
      viewBox="0 0 24 24"
      width="16"
      height="16"
      aria-hidden="true"
      focusable="false"
    >
      <path
        fill="currentColor"
        d="M14.5 2.5 21.5 9.5 19.6 10.2 15.4 14.4 16 19.4 14.4 21 9.7 16.3 4.4 21.6 2.4 21.6 2.4 19.6 7.7 14.3 3 9.6 4.6 8 9.6 8.6 13.8 4.4Z"
      />
    </svg>
  )
}
