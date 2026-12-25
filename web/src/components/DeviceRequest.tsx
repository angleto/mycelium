import { type FormEvent, type ReactNode, useEffect, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { useSearchParams } from 'react-router-dom'
import { CONNECT_CODE_PARAM } from '../shared'
import { type DevicePending, deviceApi } from '../lib/aiAssistants'
import { fmtClock, fmtDateTime } from '../lib/tz'

// The request of a device to be let in, as the person answers it: the code to
// compare, when and from where it was opened, what is granted, and the two
// answers. One component for every kind of device, because it is the whole
// defence against approving somebody else's request, and a second copy would
// be the one that drifts.
//
// A request of another kind of device than ``client`` is shown as no request
// at all: the words of this page would describe a grant that is not the one
// being given.
export function DeviceRequest({
  client,
  start,
  asking,
  startAgain,
  approved,
  denied,
  approve,
  grant,
  onApproved,
}: {
  client: string
  /** How a request begins, said while none is waiting. */
  start: string
  asking: string
  /** What to do about a code behind which nothing waits. */
  startAgain: string
  approved: string
  denied: string
  /** The label of the button that says yes. */
  approve: string
  /** What the credential will be able to do. */
  grant: (pending: DevicePending) => ReactNode
  onApproved: () => void
}) {
  const { t } = useTranslation()
  const [params, setParams] = useSearchParams()
  const requestCode = params.get(CONNECT_CODE_PARAM)
  // The answer, TAGGED with the code it answers. Tagged rather than bare
  // so the three display states can be derived at render instead of
  // written by an effect: a page with no code has nothing pending without
  // anyone having to store that, and a code whose answer has not arrived
  // is distinguishable from one whose answer was "nothing".
  const [answer, setAnswer] = useState<{ code: string; value: DevicePending | null } | null>(null)
  const [typedCode, setTypedCode] = useState('')
  const [busy, setBusy] = useState(false)
  const [notice, setNotice] = useState<string | null>(null)
  const [err, setErr] = useState<string | null>(null)

  useEffect(() => {
    if (!requestCode) return
    let live = true
    void (async () => {
      try {
        const found = await deviceApi.pending(requestCode)
        if (live) setAnswer({ code: requestCode, value: found.client === client ? found : null })
      } catch {
        // Every shape of "not a live request" is one answer from the
        // server, on purpose: a person deciding has no use for the
        // difference between never-existed, already-answered and
        // expired, and the distinctions are only useful to somebody
        // sweeping the space. So the page says what the server says.
        if (live) setAnswer({ code: requestCode, value: null })
      }
    })()
    return () => {
      live = false
    }
  }, [requestCode, client])

  // null: nothing to approve (no code, or the code matched no live
  // request). undefined: a code whose answer has not come back yet.
  const pending: DevicePending | null | undefined = !requestCode
    ? null
    : answer?.code === requestCode
      ? answer.value
      : undefined

  async function say(send: (code: string) => Promise<void>, done: string, then?: () => void) {
    if (!pending) return
    setBusy(true)
    setErr(null)
    setNotice(null)
    try {
      await send(pending.user_code)
      setNotice(done)
      const next = new URLSearchParams(params)
      next.delete(CONNECT_CODE_PARAM)
      setParams(next, { replace: true })
      then?.()
    } catch (e) {
      setErr(e instanceof Error ? e.message : String(e))
    } finally {
      setBusy(false)
    }
  }

  function onLookUp(e: FormEvent) {
    e.preventDefault()
    const next = new URLSearchParams(params)
    next.set(CONNECT_CODE_PARAM, typedCode.trim())
    setParams(next, { replace: true })
  }

  return (
    <>
      {pending === undefined ? (
        <p className="hint">{t('common.loading')}</p>
      ) : pending ? (
        <>
          <p>{asking}</p>
          {/* The comparison: a page that opened a request of its own and
              sent you here shows a code that is not the one on your screen.
              Rendered large and on its own, because a control nobody reads
              defends nothing. */}
          <p className="ext__code" aria-label={t('device.codeLabel')}>
            {pending.user_code}
          </p>
          <p className="muted">{t('device.compare')}</p>
          <dl className="ext__facts">
            <dt>{t('device.openedAt')}</dt>
            <dd>{fmtDateTime(pending.opened_at)}</dd>
            <dt>{t('device.from')}</dt>
            <dd>{pending.origin_ip ?? t('common.dashEmpty')}</dd>
            <dt>{t('device.expiresAt')}</dt>
            <dd>{fmtClock(pending.expires_at)}</dd>
          </dl>
          {grant(pending)}
          <button
            type="button"
            disabled={busy}
            onClick={() => void say(deviceApi.approve, approved, onApproved)}
          >
            {approve}
          </button>
          {/* Told, rather than left to time out: the device should stop
              asking instead of waiting for ten minutes. */}
          <button
            type="button"
            disabled={busy}
            onClick={() => void say(deviceApi.deny, denied)}
          >
            {t('device.deny')}
          </button>
        </>
      ) : (
        <>
          <p className="muted">{start}</p>
          {/* Typing the code by hand is the path that always works: a page
              opened by the device is a convenience, and a convenience is
              exactly the thing that can fail. */}
          <form onSubmit={onLookUp} className="ext__codeform">
            <label htmlFor="device-code">{t('device.enterCode')}</label>
            <input
              id="device-code"
              value={typedCode}
              onChange={(e) => setTypedCode(e.target.value)}
              placeholder={t('device.codePlaceholder')}
              autoComplete="off"
              spellCheck={false}
            />
            <button type="submit" disabled={busy || !typedCode.trim()}>
              {t('device.lookUp')}
            </button>
          </form>
          {requestCode && (
            <p className="hint">
              {t('device.noSuchRequest')} {startAgain}
            </p>
          )}
        </>
      )}
      {notice && (
        <p className="ok" role="status">
          {notice}
        </p>
      )}
      {err && (
        <p className="err" role="alert">
          {err}
        </p>
      )}
    </>
  )
}
