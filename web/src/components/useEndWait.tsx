import { useEffect, useRef, useState, type ReactNode } from 'react'
import { useTranslation } from 'react-i18next'

import { api, errMessage, workspaceHeader } from '../api/client'
import type { components } from '../shared'
import { ConfirmDialog } from './ConfirmDialog'
import { Worded } from './Said'

// Ending one is confirmed, and it can be undone. Both, because they answer
// two different mistakes: the confirmation names the two tasks, so a person
// on the wrong row of several that start alike sees it before; the undo is
// for who sees it after.
//
// Every wait ended here keeps its undo until it is closed: the mistake is
// often noticed after the next one. The latest is on top and scrolled to:
// the box has a height limit, and four long titles on a phone pass it, which
// left the undo of the wait just ended below its edge.
//
// The undo lasts as long as the page. After that a wait ended is put back
// from the list of ended waits (``EndedWaits``), with ``askBack``: confirmed
// as an end is, in the same words, and dropped from the undos here, which
// would otherwise go on saying it no longer waits.
//
// A page has ONE of these, and its parts share ``ask`` and ``askBack``; two
// of them would draw one set of undos over the other.

type Wait = components['schemas']['Wait']
type Ended = components['schemas']['Ended']

/** What the confirmation says of a wait: both tasks and what ending it does. */
export type EndedWait = Pick<
  Wait,
  'id' | 'type' | 'reason' | 'predecessor_title' | 'successor_title' | 'holding' | 'other_holds'
>

/** The one gesture that ends a wait and puts one back: ``ask`` and
 *  ``askBack`` open the confirmations, ``ui`` is the dialogs and the undo of
 *  each one ended. ``onChanged`` runs after each act, so the surface reads
 *  what is true now. */
export function useEndWait(onChanged: () => void | Promise<void>): {
  ask: (w: EndedWait) => void
  askBack: (e: Ended) => void
  ui: ReactNode
} {
  const { t } = useTranslation()
  const [asked, setAsked] = useState<EndedWait | null>(null)
  const [askedErr, setAskedErr] = useState<string | null>(null)
  const [ended, setEnded] = useState<{ wait: EndedWait; err: string | null }[]>([])
  const [busy, setBusy] = useState(false)
  const [back, setBack] = useState<Ended | null>(null)
  const [backErr, setBackErr] = useState<string | null>(null)
  const box = useRef<HTMLDivElement>(null)
  const latest = ended[0]?.wait.id
  useEffect(() => {
    if (box.current) box.current.scrollTop = 0
  }, [latest])

  const forget = (id: string) => setEnded((all) => all.filter((e) => e.wait.id !== id))

  async function end(w: EndedWait) {
    setBusy(true)
    const { error } = await api.DELETE('/dependencies/{dependency_id}', {
      params: { header: workspaceHeader(), path: { dependency_id: w.id } },
    })
    setBusy(false)
    if (error) {
      setAskedErr(errMessage(error))
      return
    }
    setAsked(null)
    setEnded((all) => [{ wait: w, err: null }, ...all.filter((e) => e.wait.id !== w.id)])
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
      const err = errMessage(error)
      setEnded((all) => all.map((e) => (e.wait.id === w.id ? { ...e, err } : e)))
      return
    }
    forget(w.id)
    await onChanged()
  }

  async function putBack(e: Ended) {
    setBusy(true)
    const { error } = await api.POST('/dependencies/restore', {
      params: { header: workspaceHeader() },
      body: { dependency_id: e.id },
    })
    setBusy(false)
    if (error) {
      setBackErr(errMessage(error))
      return
    }
    setBack(null)
    forget(e.id)
    await onChanged()
  }

  function then(w: EndedWait): ReactNode {
    const theirs = { successor: w.successor_title }
    if (!w.holding) return <Worded say={(m) => t('waits.then.nothing', m)} theirs={theirs} />
    return w.other_holds > 0 ? (
      <Worded
        say={(m) => t('waits.then.others', { ...m, count: w.other_holds })}
        theirs={theirs}
      />
    ) : (
      <Worded say={(m) => t('waits.then.free', m)} theirs={theirs} />
    )
  }

  // The titles and the reason beside a button that acts: each is its own.
  const both = (w: { successor_title: string; predecessor_title: string }) => ({
    successor: w.successor_title,
    predecessor: w.predecessor_title,
  })
  const why = (reason: string | null | undefined) =>
    reason ? (
      <Worded say={(m) => t('waits.reason', m)} theirs={{ reason }} />
    ) : (
      t('waits.noReason')
    )

  const ui = (
    <>
      {ended.length > 0 && (
        <div ref={box} className="waitnotice waitnotice--ended" role="status">
          <ul className="waitnotice__list">
            {ended.map(({ wait, err }) => (
              <li key={wait.id} className="waitnotice__row">
                <span className="waitnotice__text">
                  <Worded say={(m) => t('waits.ended', m)} theirs={both(wait)} />
                  {err && <span className="err">{err}</span>}
                </span>
                <button
                  type="button"
                  className="btn--sm"
                  disabled={busy}
                  onClick={() => void undo(wait)}
                >
                  {t('waits.undo')}
                </button>
                <button
                  type="button"
                  className="btn--sm btn--ghost"
                  onClick={() => forget(wait.id)}
                >
                  {t('common.close')}
                </button>
              </li>
            ))}
          </ul>
        </div>
      )}
      {asked && (
        <ConfirmDialog
          title={t('waits.confirmTitle')}
          intro={
            <Worded say={(m) => t(`waits.sentence.${asked.type}`, m)} theirs={both(asked)} />
          }
          confirmLabel={t('waits.end')}
          busy={busy}
          error={askedErr}
          onConfirm={() => void end(asked)}
          onClose={() => setAsked(null)}
        >
          <p>{why(asked.reason)}</p>
          <p>
            <strong>{then(asked)}</strong>
          </p>
        </ConfirmDialog>
      )}
      {back && (
        <ConfirmDialog
          title={t('waits.backTitle')}
          intro={
            <Worded say={(m) => t(`waits.sentence.${back.type}`, m)} theirs={both(back)} />
          }
          confirmLabel={t('waits.putBack')}
          busy={busy}
          error={backErr}
          onConfirm={() => void putBack(back)}
          onClose={() => setBack(null)}
        >
          <p>{why(back.reason)}</p>
          <p>
            <strong>
              <Worded
                say={(m) => t(back.would_hold ? 'waits.backThen.holds' : 'waits.backThen.nothing', m)}
                theirs={{ successor: back.successor_title }}
              />
            </strong>
          </p>
        </ConfirmDialog>
      )}
    </>
  )
  return {
    ask: (w) => {
      setAskedErr(null)
      setAsked(w)
    },
    askBack: (e) => {
      setBackErr(null)
      setBack(e)
    },
    ui,
  }
}
