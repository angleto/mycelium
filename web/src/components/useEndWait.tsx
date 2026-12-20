import { useState, type ReactNode } from 'react'
import { useTranslation } from 'react-i18next'

import { api, errMessage, workspaceHeader } from '../api/client'
import type { components } from '../shared'
import { ConfirmDialog } from './ConfirmDialog'

// Ending one is confirmed, and it can be undone. Both, because they answer
// two different mistakes: the confirmation names the two tasks, so a person
// on the wrong row of several that start alike sees it before; the undo is
// for who sees it after.

type Wait = components['schemas']['Wait']

/** What the confirmation says of a wait: both tasks and what ending it does. */
export type EndedWait = Pick<
  Wait,
  'id' | 'type' | 'reason' | 'predecessor_title' | 'successor_title' | 'holding' | 'other_holds'
>

/** The one gesture that ends a wait: ``ask`` opens the confirmation, ``ui``
 *  is the dialog and, once it is done, the undo. ``onChanged`` runs after
 *  each, so the surface reads what is true now. */
export function useEndWait(onChanged: () => void | Promise<void>): {
  ask: (w: EndedWait) => void
  ui: ReactNode
} {
  const { t } = useTranslation()
  const [asked, setAsked] = useState<EndedWait | null>(null)
  const [ended, setEnded] = useState<EndedWait | null>(null)
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState<string | null>(null)

  async function end(w: EndedWait) {
    setBusy(true)
    const { error } = await api.DELETE('/dependencies/{dependency_id}', {
      params: { header: workspaceHeader(), path: { dependency_id: w.id } },
    })
    setBusy(false)
    if (error) {
      setErr(errMessage(error))
      return
    }
    setAsked(null)
    setEnded(w)
    await onChanged()
  }

  async function undo(w: EndedWait) {
    setBusy(true)
    const { error } = await api.POST('/dependencies/restore', {
      params: { header: workspaceHeader() },
      body: { dependency_id: w.id },
    })
    setBusy(false)
    if (error) {
      setErr(errMessage(error))
      return
    }
    setErr(null)
    setEnded(null)
    await onChanged()
  }

  function then(w: EndedWait): string {
    if (!w.holding) return t('waits.then.nothing', { successor: w.successor_title })
    return w.other_holds > 0
      ? t('waits.then.others', { successor: w.successor_title, count: w.other_holds })
      : t('waits.then.free', { successor: w.successor_title })
  }

  const ui = (
    <>
      {ended && (
        <div className="waitnotice waitnotice--ended" role="status">
          <span>
            {t('waits.ended', {
              successor: ended.successor_title,
              predecessor: ended.predecessor_title,
            })}
          </span>
          <button
            type="button"
            className="btn--sm"
            disabled={busy}
            onClick={() => void undo(ended)}
          >
            {t('waits.undo')}
          </button>
          <button type="button" className="btn--sm btn--ghost" onClick={() => setEnded(null)}>
            {t('common.close')}
          </button>
          {err && !asked && <p className="err">{err}</p>}
        </div>
      )}
      {asked && (
        <ConfirmDialog
          title={t('waits.confirmTitle')}
          intro={t(`waits.sentence.${asked.type}`, {
            successor: asked.successor_title,
            predecessor: asked.predecessor_title,
          })}
          confirmLabel={t('waits.end')}
          busy={busy}
          error={err}
          onConfirm={() => void end(asked)}
          onClose={() => setAsked(null)}
        >
          <p>{asked.reason ? t('waits.reason', { reason: asked.reason }) : t('waits.noReason')}</p>
          <p>
            <strong>{then(asked)}</strong>
          </p>
        </ConfirmDialog>
      )}
    </>
  )
  return {
    ask: (w) => {
      setErr(null)
      setAsked(w)
    },
    ui,
  }
}
