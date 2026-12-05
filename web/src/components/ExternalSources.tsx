import { useEffect, useState, type FormEvent } from 'react'
import { useTranslation } from 'react-i18next'
import { useSearchParams } from 'react-router-dom'
import { api, errMessage, workspaceHeader } from '../api/client'
import type { components } from '../shared'

// Settings -> Connections -> External sources (docs/adr/0095).
//
// A remote MCP server the person connected Mycelium to, as an OAuth client:
// Mycelium discovers the server's authorization, registers itself and sends
// the browser to the server's consent page, which comes back to the API's
// callback and then here with `?mcp=<outcome>`. Each connection is the
// person's own; a teammate does not see it. No token ever reaches this page.

type Connection = components['schemas']['McpConnectionOut']
type Status = Connection['status']

const OUTCOMES = ['connected', 'denied', 'failed', 'invalid', 'busy'] as const
type Outcome = (typeof OUTCOMES)[number]

function thrownMessage(e: unknown): string {
  return e instanceof Error ? e.message : String(e)
}

export function ExternalSources() {
  const { t } = useTranslation()
  const [params, setParams] = useSearchParams()
  const [rows, setRows] = useState<Connection[]>([])
  const [loading, setLoading] = useState(true)
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState<string | null>(null)
  const [tick, setTick] = useState(0)
  const [showForm, setShowForm] = useState(false)
  const [name, setName] = useState('')
  const [url, setUrl] = useState('')

  // The callback's answer, read once and then dropped from the address bar
  // so a reload does not repeat it.
  const raw = params.get('mcp')
  const [outcome] = useState<Outcome | null>(
    OUTCOMES.includes(raw as Outcome) ? (raw as Outcome) : null,
  )
  useEffect(() => {
    if (raw === null) return
    const next = new URLSearchParams(params)
    next.delete('mcp')
    setParams(next, { replace: true })
  }, [raw, params, setParams])

  useEffect(() => {
    let live = true
    void (async () => {
      try {
        const { data, error } = await api.GET('/mcp-connections', {
          params: { header: workspaceHeader() },
        })
        if (!live) return
        if (error) setErr(errMessage(error))
        else setRows(data ?? [])
      } catch (e) {
        if (live) setErr(thrownMessage(e))
      } finally {
        if (live) setLoading(false)
      }
    })()
    return () => {
      live = false
    }
  }, [tick])

  /** Sends the browser to the server's consent page, or shows why not. */
  async function toConsent(p: Promise<{ data?: { authorize_url: string }; error?: unknown }>) {
    setErr(null)
    setBusy(true)
    try {
      const { data, error } = await p
      if (error || !data) {
        setErr(errMessage(error))
        return
      }
      window.location.assign(data.authorize_url)
    } catch (e) {
      setErr(thrownMessage(e))
    } finally {
      setBusy(false)
    }
  }

  function onCreate(e: FormEvent) {
    e.preventDefault()
    void toConsent(
      api.POST('/mcp-connections', {
        params: { header: workspaceHeader() },
        body: { name, server_url: url },
      }),
    )
  }

  function onReconnect(c: Connection) {
    void toConsent(
      api.POST('/mcp-connections/{connection_id}/consent', {
        params: { header: workspaceHeader(), path: { connection_id: c.id } },
      }),
    )
  }

  async function onDisconnect(c: Connection) {
    if (!window.confirm(t('externalSources.disconnectConfirm', { name: c.name }))) return
    setErr(null)
    setBusy(true)
    try {
      const { error } = await api.POST('/mcp-connections/{connection_id}/disconnect', {
        params: { header: workspaceHeader(), path: { connection_id: c.id } },
      })
      if (error) setErr(errMessage(error))
      setTick((n) => n + 1)
    } catch (e) {
      setErr(thrownMessage(e))
    } finally {
      setBusy(false)
    }
  }

  async function onDelete(c: Connection) {
    if (!window.confirm(t('externalSources.deleteConfirm', { name: c.name }))) return
    setErr(null)
    setBusy(true)
    try {
      const { error } = await api.DELETE('/mcp-connections/{connection_id}', {
        params: { header: workspaceHeader(), path: { connection_id: c.id } },
      })
      if (error) setErr(errMessage(error))
      setTick((n) => n + 1)
    } catch (e) {
      setErr(thrownMessage(e))
    } finally {
      setBusy(false)
    }
  }

  function statusLabel(s: Status): string {
    return t(`externalSources.status.${s}`)
  }

  return (
    <section className="card card--wide">
      <h2>{t('externalSources.title')}</h2>
      <p>{t('externalSources.intro')}</p>
      {outcome && (
        <p className={outcome === 'connected' ? 'hint' : 'err'} role="status">
          {t(`externalSources.outcome.${outcome}`)}
        </p>
      )}
      {err && (
        <p className="err" role="alert">
          {err}
        </p>
      )}
      {loading && <p>{t('home.loading')}</p>}
      {!loading && rows.length === 0 && <p className="muted">{t('externalSources.empty')}</p>}

      {rows.length > 0 && (
        <ul className="ingest__list">
          {rows.map((c) => (
            <li
              key={c.id}
              className={
                c.status === 'revoked' ? 'ingest__item ingest__item--revoked' : 'ingest__item'
              }
            >
              <div className="ingest__head">
                <strong>{c.name}</strong>
                <code className="ingest__prefix">{c.server_url}</code>
                <span className="ingest__actions">
                  {c.status !== 'revoked' && c.status !== 'active' && (
                    <button
                      type="button"
                      className="btn--sm"
                      disabled={busy}
                      onClick={() => onReconnect(c)}
                    >
                      {t('externalSources.reconnect')}
                    </button>
                  )}
                  {c.status !== 'revoked' && (
                    <button
                      type="button"
                      className="btn--sm btn--danger"
                      disabled={busy}
                      onClick={() => void onDisconnect(c)}
                    >
                      {t('externalSources.disconnect')}
                    </button>
                  )}
                  {c.status === 'revoked' && (
                    <button
                      type="button"
                      className="btn--sm btn--danger"
                      disabled={busy}
                      onClick={() => void onDelete(c)}
                    >
                      {t('externalSources.delete')}
                    </button>
                  )}
                </span>
              </div>
              <p className="ingest__meta muted">
                {statusLabel(c.status)}
                {c.last_error && (
                  <>
                    {' · '}
                    {t(`externalSources.errors.${c.last_error}`, {
                      defaultValue: c.last_error,
                    })}
                  </>
                )}
                {c.connected_at && (
                  <>
                    {' · '}
                    {t('externalSources.connectedAt', {
                      when: new Date(c.connected_at).toLocaleDateString(),
                    })}
                  </>
                )}
                {c.client_secret_expires_at && c.status !== 'revoked' && (
                  <>
                    {' · '}
                    {t('externalSources.secretExpires', {
                      when: new Date(c.client_secret_expires_at).toLocaleDateString(),
                    })}
                  </>
                )}
              </p>
            </li>
          ))}
        </ul>
      )}

      {!showForm && (
        <button type="button" className="btn--sm" onClick={() => setShowForm(true)}>
          {t('externalSources.connect')}
        </button>
      )}
      {showForm && (
        <form onSubmit={onCreate}>
          <label>
            {t('externalSources.name')}
            <input
              required
              maxLength={120}
              value={name}
              onChange={(e) => setName(e.target.value)}
            />
          </label>
          <label>
            {t('externalSources.serverUrl')}
            <input
              required
              type="url"
              maxLength={2048}
              placeholder="https://"
              value={url}
              onChange={(e) => setUrl(e.target.value)}
            />
          </label>
          <p className="hint">{t('externalSources.serverUrlHint')}</p>
          <button type="submit" className="btn--sm" disabled={busy}>
            {t('externalSources.confirmConnect')}
          </button>{' '}
          <button type="button" className="btn--sm btn--ghost" onClick={() => setShowForm(false)}>
            {t('externalSources.cancel')}
          </button>
        </form>
      )}
    </section>
  )
}
