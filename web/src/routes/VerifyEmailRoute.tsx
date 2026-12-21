import { useEffect, useRef, useState } from 'react'
import { Link, useNavigate, useSearchParams } from 'react-router-dom'
import { useTranslation } from 'react-i18next'
import { api, establishSession } from '../api/client'
import { rememberDeviceToken } from '../auth/deviceTokens'

// The device token is kept by address, and the link does not say which one:
// the account does. Without an answer nothing is kept, and the next password
// login on this browser is counted as an unrecognised one.
async function rememberThisBrowser(token: string, deviceToken: string | null | undefined) {
  try {
    const { data } = await api.GET('/auth/me', { headers: { Authorization: `Bearer ${token}` } })
    if (data) rememberDeviceToken(data.email, deviceToken)
  } catch {
    // Offline after the confirmation: nothing to keep.
  }
}

type Outcome = 'in' | 'verified' | 'refused'

// Consumes ?token= from the verification link, then logs the user in.
// 'verified' is the address confirmed with no session opened: the link is
// spent, and the way in is the login form.
async function confirm(token: string): Promise<Outcome> {
  try {
    const { data, response } = await api.POST('/auth/verify-email', { body: { token } })
    if (!response.ok || !data) return 'refused'
    try {
      await establishSession(data.token, data.refresh_token ?? undefined)
      void rememberThisBrowser(data.token, data.device_token)
      return 'in'
    } catch {
      return 'verified'
    }
  } catch {
    return 'refused'
  }
}

export function VerifyEmailRoute() {
  const { t } = useTranslation()
  const navigate = useNavigate()
  const [params] = useSearchParams()
  const [failed, setFailed] = useState(false)
  const token = params.get('token') ?? ''
  // The server takes a token once, and an effect may run more than once: the
  // answer is kept with its token, and a second run waits for the same one.
  const sent = useRef<{ token: string; outcome: Promise<Outcome> } | null>(null)

  useEffect(() => {
    let active = true
    if (sent.current?.token !== token) sent.current = { token, outcome: confirm(token) }
    void sent.current.outcome.then((outcome) => {
      if (!active) return
      if (outcome === 'refused') setFailed(true)
      else navigate(outcome === 'in' ? '/' : '/login', { replace: true })
    })
    return () => {
      active = false
    }
  }, [token, navigate])

  return (
    <section className="card">
      <h1>{t('verify.title')}</h1>
      {failed ? (
        <>
          <p className="err">{t('verify.failed')}</p>
          <p className="hint">
            <Link to="/login">{t('auth.toLogin')}</Link>
          </p>
        </>
      ) : (
        <p>{t('verify.working')}</p>
      )}
    </section>
  )
}
