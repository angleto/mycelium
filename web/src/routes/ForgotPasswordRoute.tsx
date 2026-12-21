import { useState, type FormEvent } from 'react'
import { Link } from 'react-router-dom'
import { useTranslation } from 'react-i18next'
import { api, errMessage } from '../api/client'

// Enumeration-safe: the response is the same whether or not the
// address exists, so success always shows the neutral "done" message. A
// refusal (too many requests from this network) says nothing about the
// address and is shown as it is.
export function ForgotPasswordRoute() {
  const { t } = useTranslation()
  const [email, setEmail] = useState('')
  const [busy, setBusy] = useState(false)
  const [done, setDone] = useState(false)
  const [err, setErr] = useState<string | null>(null)

  async function onSubmit(e: FormEvent) {
    e.preventDefault()
    setBusy(true)
    setErr(null)
    const { error, response } = await api.POST('/auth/forgot-password', { body: { email } })
    setBusy(false)
    if (response.ok) {
      setDone(true)
    } else {
      setErr(errMessage(error))
    }
  }

  return (
    <form className="card" onSubmit={(e) => void onSubmit(e)}>
      <h1>{t('forgot.title')}</h1>
      {err && <p className="err">{err}</p>}
      {done ? (
        <p className="ok">{t('forgot.done')}</p>
      ) : (
        <>
          <label>
            {t('auth.email')}
            <input
              type="email"
              required
              value={email}
              onChange={(e) => setEmail(e.target.value)}
            />
          </label>
          <button type="submit" disabled={busy}>
            {busy ? t('auth.working') : t('forgot.submit')}
          </button>
        </>
      )}
      <p className="hint">
        <Link to="/login">{t('auth.toLogin')}</Link>
      </p>
    </form>
  )
}
