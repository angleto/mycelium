import { useCallback, useEffect, useState, type FormEvent } from 'react'
import { useTranslation } from 'react-i18next'

import { api, errMessage } from '../api/client'
import { createPasskey, passkeysAvailable } from '../lib/webauthn'
import type { components } from '../shared'

// The person's passkeys (docs/adr/0112, task 6568cd4d): what signs the
// confirmation of an act a model proposed. More than one may be kept, each
// revocable. Registering asks for the password, because a session alone is
// what a model on the same machine can read.

type Passkey = components['schemas']['PasskeyOut']

export function PasskeySettings() {
  const { t, i18n } = useTranslation()
  const [keys, setKeys] = useState<Passkey[] | null>(null)
  const [adding, setAdding] = useState(false)
  const [password, setPassword] = useState('')
  const [name, setName] = useState('')
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState('')

  const load = useCallback(async () => {
    const { data, error } = await api.GET('/passkeys')
    if (error) setErr(errMessage(error))
    else setKeys(data)
  }, [])

  useEffect(() => {
    void (async () => {
      await load()
    })()
  }, [load])

  const when = (iso: string) =>
    new Date(iso).toLocaleDateString(i18n.language, {
      day: 'numeric',
      month: 'short',
      year: 'numeric',
    })

  async function onAdd(e: FormEvent) {
    e.preventDefault()
    setBusy(true)
    setErr('')
    try {
      const begun = await api.POST('/passkeys/begin', { body: { password } })
      if (begun.error) {
        setErr(errMessage(begun.error))
        return
      }
      let credential: Record<string, unknown>
      try {
        credential = await createPasskey(begun.data.options)
      } catch {
        setErr(t('passkeys.cancelled'))
        return
      }
      const made = await api.POST('/passkeys', {
        body: { challenge_id: begun.data.challenge_id, name, credential },
      })
      if (made.error) {
        setErr(errMessage(made.error))
        return
      }
      setAdding(false)
      setPassword('')
      setName('')
      await load()
    } finally {
      setBusy(false)
    }
  }

  async function onRevoke(id: string) {
    setErr('')
    const { error } = await api.DELETE('/passkeys/{passkey_id}', {
      params: { path: { passkey_id: id } },
    })
    if (error) setErr(errMessage(error))
    await load()
  }

  return (
    <section className="card" id="passkeys">
      <h2>{t('passkeys.title')}</h2>
      <p className="hint">{t('passkeys.intro')}</p>
      {err && <p className="err">{err}</p>}
      {keys === null && !err && <p>{t('home.loading')}</p>}
      {keys?.length === 0 && <p className="hint">{t('passkeys.none')}</p>}
      {keys && keys.length > 0 && (
        <ul className="passkeys">
          {keys.map((k) => (
            <li key={k.id}>
              <strong>{k.name}</strong>{' '}
              <span className="hint">
                {t('passkeys.added', { when: when(k.created_at) })}
                {k.last_used_at ? ` · ${t('passkeys.used', { when: when(k.last_used_at) })}` : ''}
              </span>{' '}
              <button type="button" className="btn" onClick={() => void onRevoke(k.id)}>
                {t('passkeys.revoke')}
              </button>
            </li>
          ))}
        </ul>
      )}
      {!passkeysAvailable() && <p className="hint">{t('passkeys.unsupported')}</p>}
      {passkeysAvailable() && !adding && (
        <button type="button" onClick={() => setAdding(true)}>
          {t('passkeys.add')}
        </button>
      )}
      {adding && (
        <form onSubmit={(e) => void onAdd(e)}>
          <label>
            {t('passkeys.name')}
            <input required maxLength={80} value={name} onChange={(e) => setName(e.target.value)} />
          </label>
          <label>
            {t('passkeys.password')}
            <input
              required
              type="password"
              autoComplete="current-password"
              value={password}
              onChange={(e) => setPassword(e.target.value)}
            />
          </label>
          <button type="submit" disabled={busy}>
            {t('passkeys.create')}
          </button>{' '}
          <button type="button" className="btn" onClick={() => setAdding(false)}>
            {t('passkeys.cancel')}
          </button>
        </form>
      )}
    </section>
  )
}
