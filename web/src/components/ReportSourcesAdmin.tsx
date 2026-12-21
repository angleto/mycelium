import { useEffect, useState, type FormEvent } from 'react'
import { useTranslation } from 'react-i18next'
import { api, errMessage } from '../api/client'
import { fmtDateTime } from '../lib/tz'
import type { components } from '../shared'

// Platform-admin only (rendered behind the is_admin + admin-mode gate in
// SettingsPlatformRoute). The other installations that report problems here
// over the signed channel (docs/adr/0130): register one, read its pairing
// code once, compare the key fingerprint with the one shown there, suspend
// or resume it, revoke it. Pairing again replaces the key, which is how a
// key is rotated and a revoked installation brought back.

type Source = components['schemas']['ReportSourceView']
type Code = components['schemas']['ReportPairingCode']

export function ReportSourcesAdmin() {
  const { t } = useTranslation()
  const [sources, setSources] = useState<Source[] | null>(null)
  const [name, setName] = useState('')
  const [code, setCode] = useState<Code | null>(null)
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState<string | null>(null)

  // Bumped after every change, so the list is read again from the server.
  const [version, setVersion] = useState(0)

  useEffect(() => {
    let active = true
    void (async () => {
      const { data, error } = await api.GET('/admin/report-sources')
      if (!active) return
      if (error) setErr(errMessage(error))
      else setSources(data ?? [])
    })()
    return () => {
      active = false
    }
  }, [version])

  async function run(act: () => Promise<{ error?: unknown }>) {
    if (busy) return
    setBusy(true)
    setErr(null)
    try {
      const { error } = await act()
      if (error) setErr(errMessage(error))
    } finally {
      setVersion((v) => v + 1)
      setBusy(false)
    }
  }

  async function create(e: FormEvent) {
    e.preventDefault()
    const clean = name.trim()
    if (!clean) return
    await run(async () => {
      const res = await api.POST('/admin/report-sources', { body: { name: clean } })
      if (!res.error) setName('')
      return res
    })
  }

  async function issue(source: Source) {
    if (source.key_fingerprint && !window.confirm(t('reportSources.confirmRepair'))) return
    await run(async () => {
      const res = await api.POST('/admin/report-sources/pairing-code', {
        body: { source_id: source.id },
      })
      if (res.data) setCode(res.data)
      return res
    })
  }

  async function suspend(source: Source, suspended: boolean) {
    await run(() =>
      api.POST('/admin/report-sources/suspend', {
        body: { source_id: source.id, suspended },
      }),
    )
  }

  async function revoke(source: Source) {
    if (!window.confirm(t('reportSources.confirmRevoke', { name: source.name }))) return
    await run(() =>
      api.POST('/admin/report-sources/revoke', { body: { source_id: source.id } }),
    )
  }

  function stateOf(s: Source): string {
    if (s.status === 'revoked') return t('reportSources.stateRevoked')
    if (s.suspended) return t('reportSources.stateSuspended')
    if (s.status === 'active') return t('reportSources.stateActive')
    return t('reportSources.statePending')
  }

  return (
    <section className="card" aria-labelledby="report-sources-title">
      <h2 id="report-sources-title">{t('reportSources.title')}</h2>
      <p className="hint">{t('reportSources.hint')}</p>
      {err && <p className="err">{err}</p>}
      {code && (
        <div className="ok" role="status">
          <p>{t('reportSources.codeOnce')}</p>
          <p>
            <code aria-label={t('reportSources.codeLabel')}>{code.code}</code>{' '}
            {t('reportSources.codeExpires', { at: fmtDateTime(code.expires_at) })}
          </p>
          <button type="button" className="btn--sm btn--ghost" onClick={() => setCode(null)}>
            {t('reportSources.codeDone')}
          </button>
        </div>
      )}
      <form className="row" onSubmit={(e) => void create(e)}>
        <label htmlFor="report-source-name">{t('reportSources.name')}</label>
        <input
          id="report-source-name"
          value={name}
          maxLength={120}
          onChange={(e) => setName(e.target.value)}
        />
        <button type="submit" className="btn--sm" disabled={busy || !name.trim()}>
          {t('reportSources.add')}
        </button>
      </form>
      {sources === null ? (
        <p className="hint">…</p>
      ) : sources.length === 0 ? (
        <p className="hint">{t('reportSources.empty')}</p>
      ) : (
        <table>
          <thead>
            <tr>
              <th>{t('reportSources.name')}</th>
              <th>{t('reportSources.state')}</th>
              <th>{t('reportSources.fingerprint')}</th>
              <th>{t('reportSources.lastSeen')}</th>
              <th>
                <span className="sr-only">{t('reportSources.actions')}</span>
              </th>
            </tr>
          </thead>
          <tbody>
            {sources.map((s) => (
              <tr key={s.id}>
                <td>{s.name}</td>
                <td>
                  {stateOf(s)}
                  {s.pairing_pending && s.pairing_expires_at && (
                    <span className="hint">
                      {' '}
                      {t('reportSources.codePending', { at: fmtDateTime(s.pairing_expires_at) })}
                    </span>
                  )}
                </td>
                <td>{s.key_fingerprint ? <code>{s.key_fingerprint}</code> : '—'}</td>
                <td>{s.last_seen_at ? fmtDateTime(s.last_seen_at) : '—'}</td>
                <td className="row">
                  <button
                    type="button"
                    className="btn--sm btn--ghost"
                    disabled={busy}
                    onClick={() => void issue(s)}
                  >
                    {s.key_fingerprint ? t('reportSources.repair') : t('reportSources.pair')}
                  </button>
                  {s.status === 'active' && (
                    <button
                      type="button"
                      className="btn--sm btn--ghost"
                      disabled={busy}
                      onClick={() => void suspend(s, !s.suspended)}
                    >
                      {s.suspended ? t('reportSources.resume') : t('reportSources.suspend')}
                    </button>
                  )}
                  {s.status !== 'revoked' && (
                    <button
                      type="button"
                      className="btn--sm btn--ghost"
                      disabled={busy}
                      onClick={() => void revoke(s)}
                    >
                      {t('reportSources.revoke')}
                    </button>
                  )}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </section>
  )
}
