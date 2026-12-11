import { useCallback, useEffect, useState } from 'react'
import { Link, useParams, useSearchParams } from 'react-router-dom'
import { useTranslation } from 'react-i18next'

import { api, errMessage, workspaceHeader } from '../api/client'
import { getSession, switchWorkspace } from '../auth/session'
import { signWithPasskey } from '../lib/webauthn'
import type { components } from '../shared'

// An act reserved to a person, proposed by a model over MCP (task 6568cd4d).
// Nothing has happened yet: it runs when the person confirms it here, in their
// own session, and it runs as theirs. So the page shows exactly what would
// run, each argument named in words and each object by its title, and who
// proposed it; the confirmation sends back the digest of the arguments shown,
// and the server refuses it if they, or the objects, are not what was read.
//
// Confirming is signed with the person's passkey (docs/adr/0112): the page
// asks the server for a challenge bound to this proposal and to what it
// shows, the authenticator signs it after verifying the person, and the
// assertion goes back with the confirmation. A session alone, which a model
// on the same machine can read, confirms nothing.

type Confirmation = components['schemas']['ConfirmationOut']

function useWhen() {
  const { i18n } = useTranslation()
  return (iso: string) =>
    new Date(iso).toLocaleString(i18n.language, {
      day: 'numeric',
      month: 'short',
      hour: '2-digit',
      minute: '2-digit',
    })
}

function Fields({ c }: { c: Confirmation }) {
  const { t } = useTranslation()
  if (c.fields.length === 0) return <p className="hint">{t('confirmations.noArguments')}</p>
  return (
    <dl className="confirmation__fields">
      {c.fields.map((f) => (
        <div key={f.name} className="confirmation__field">
          <dt>{f.label}</dt>
          <dd>
            {f.objects.length > 0 ? (
              <ul>
                {f.objects.map((o) => (
                  <li key={o.id}>
                    {o.label ?? <em>{t('confirmations.gone')}</em>}{' '}
                    <span className="hint">{o.id.slice(0, 8)}</span>
                  </li>
                ))}
              </ul>
            ) : (
              f.value
            )}
          </dd>
        </div>
      ))}
    </dl>
  )
}

export function ConfirmationsRoute() {
  const { t } = useTranslation()
  const when = useWhen()
  const [items, setItems] = useState<Confirmation[] | null>(null)
  const [err, setErr] = useState('')

  useEffect(() => {
    void (async () => {
      const { data, error } = await api.GET('/confirmations', {
        params: { header: workspaceHeader(), query: {} },
      })
      if (error) setErr(errMessage(error))
      else setItems(data.confirmations)
    })()
  }, [])

  return (
    <section className="card card--wide confirmations">
      <h1>{t('confirmations.title')}</h1>
      <p className="hint">{t('confirmations.intro')}</p>
      {err && <p className="error">{err}</p>}
      {items === null && !err && <p className="hint">{t('common.loading')}</p>}
      {items?.length === 0 && <p className="hint">{t('confirmations.none')}</p>}
      <ul className="confirmations__list">
        {items?.map((c) => (
          <li key={c.id}>
            <Link to={`/confirmations/${c.id}`}>{c.summary}</Link>{' '}
            <span className="hint">
              {t('confirmations.proposedBy', { who: c.proposed_by })} ·{' '}
              {t('confirmations.expires', { when: when(c.expires_at) })}
            </span>
          </li>
        ))}
      </ul>
    </section>
  )
}

type Busy = 'confirm' | 'decline' | null

export function ConfirmationRoute() {
  const { id = '' } = useParams<{ id: string }>()
  const [search] = useSearchParams()
  const { t } = useTranslation()
  const when = useWhen()
  const [c, setC] = useState<Confirmation | null>(null)
  const [missing, setMissing] = useState(false)
  const [err, setErr] = useState('')
  const [busy, setBusy] = useState<Busy>(null)
  const [done, setDone] = useState<'confirmed' | 'declined' | null>(null)
  const [noPasskey, setNoPasskey] = useState(false)

  // The link names the workspace the act was proposed in: open it there.
  const workspace = search.get('workspace')
  const current = getSession()?.workspaceId
  const elsewhere = !!workspace && !!current && workspace !== current
  useEffect(() => {
    if (elsewhere && workspace) switchWorkspace(workspace)
  }, [elsewhere, workspace])

  const load = useCallback(async () => {
    const { data, error, response } = await api.GET('/confirmations/{confirmation_id}', {
      params: { header: workspaceHeader(), path: { confirmation_id: id } },
    })
    if (error) {
      if (response.status === 404) setMissing(true)
      else setErr(errMessage(error))
      return
    }
    setC(data)
  }, [id])

  useEffect(() => {
    if (elsewhere) return
    void (async () => {
      await load()
    })()
  }, [load, elsewhere])

  async function confirmWithPasskey(c: Confirmation) {
    const issued = await api.POST('/confirmations/challenge', {
      params: { header: workspaceHeader() },
      body: { confirmation_id: c.id },
    })
    if (issued.error) {
      if ((issued.error as { code?: string }).code === 'confirmation.passkey_none') {
        setNoPasskey(true)
      }
      return issued
    }
    let assertion: Record<string, unknown>
    try {
      assertion = await signWithPasskey(issued.data.options)
    } catch {
      // Cancelled, timed out, or no passkey of this person's on this device.
      setErr(t('confirmations.unsigned'))
      return null
    }
    return api.POST('/confirmations/confirm', {
      params: { header: workspaceHeader() },
      body: {
        confirmation_id: c.id,
        params_digest: c.params_digest,
        challenge_id: issued.data.challenge_id,
        assertion,
      },
    })
  }

  async function decide(action: Exclude<Busy, null>) {
    if (!c) return
    setBusy(action)
    setErr('')
    setNoPasskey(false)
    const res =
      action === 'confirm'
        ? await confirmWithPasskey(c)
        : await api.POST('/confirmations/decline', {
            params: { header: workspaceHeader() },
            body: { confirmation_id: c.id },
          })
    setBusy(null)
    if (res === null) return
    if (res.error) {
      setErr(errMessage(res.error))
      await load()
      return
    }
    setDone(action === 'confirm' ? 'confirmed' : 'declined')
    await load()
  }

  if (missing) {
    return (
      <section className="card card--wide confirmation">
        <Link to="/confirmations">{t('confirmations.back')}</Link>
        <p className="hint">{t('confirmations.missing')}</p>
      </section>
    )
  }
  if (!c) {
    return (
      <section className="card card--wide confirmation">
        {err ? <p className="error">{err}</p> : <p className="hint">{t('common.loading')}</p>}
      </section>
    )
  }

  return (
    <section className="card card--wide confirmation">
      <Link to="/confirmations">{t('confirmations.back')}</Link>
      <h1>{c.summary}</h1>
      <p className="chip">{t(`confirmations.status.${c.status}`)}</p>
      <p>
        <strong>{t('confirmations.proposedBy', { who: c.proposed_by })}</strong>{' '}
        <span className="hint">
          {when(c.created_at)} · {t('confirmations.expires', { when: when(c.expires_at) })}
        </span>
      </p>
      <p className="hint">{c.description}</p>
      <h2>{t('confirmations.what')}</h2>
      <Fields c={c} />
      {err && <p className="error">{err}</p>}
      {noPasskey && (
        <p className="hint">
          <Link to="/settings#passkeys">{t('confirmations.registerPasskey')}</Link>
        </p>
      )}
      {done && <p className="hint">{t(`confirmations.done.${done}`)}</p>}
      {c.status === 'pending' && (
        <div
          className="confirmation__actions"
          role="group"
          aria-label={t('confirmations.actions')}
        >
          <p className="hint">{t('confirmations.asYours')}</p>
          <p className="hint">{t('confirmations.withPasskey')}</p>
          <button
            type="button"
            className="btn btn--primary"
            disabled={busy !== null}
            onClick={() => void decide('confirm')}
          >
            {t('confirmations.confirm')}
          </button>{' '}
          <button
            type="button"
            className="btn"
            disabled={busy !== null}
            onClick={() => void decide('decline')}
          >
            {t('confirmations.decline')}
          </button>
        </div>
      )}
    </section>
  )
}
