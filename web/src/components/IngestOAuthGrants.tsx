import { useEffect, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { api, errMessage, workspaceHeader } from '../api/client'
import type { components } from '../shared'

// The OAuth connections of one inbound connector (ADR-0091).
//
// An application connected through OAuth (a Zapier app, an n8n credential)
// holds tokens bound to exactly one connector, issued when the connector's
// person approved it on the consent page. This lists who holds them, with
// the redirect target the approval sent them to -- the part a client cannot
// choose for itself, as on the consent page -- and lets the person revoke a
// grant: its access and refresh tokens stop at once, the connector and its
// key are untouched. Revoked grants stay in the record, hidden behind a
// toggle, because "who could deliver here, and until when" is worth keeping.

type Grant = components['schemas']['IngestOAuthGrantOut']

function thrownMessage(e: unknown): string {
  return e instanceof Error ? e.message : String(e)
}

export function IngestOAuthGrants({ connectorId }: { connectorId: string }) {
  const { t } = useTranslation()
  const [grants, setGrants] = useState<Grant[] | null>(null)
  const [err, setErr] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const [showRevoked, setShowRevoked] = useState(false)
  const [tick, setTick] = useState(0)

  useEffect(() => {
    let live = true
    void (async () => {
      try {
        const { data, error } = await api.GET('/ingest-connectors/{connector_id}/oauth-grants', {
          params: { header: workspaceHeader(), path: { connector_id: connectorId } },
        })
        if (!live) return
        if (error) {
          setErr(errMessage(error))
          setGrants([])
        } else {
          setGrants(data ?? [])
        }
      } catch (e) {
        if (!live) return
        setErr(thrownMessage(e))
        setGrants([])
      }
    })()
    return () => {
      live = false
    }
  }, [connectorId, tick])

  async function onRevoke(g: Grant) {
    if (!window.confirm(t('ingestConnectors.grantRevokeConfirm', { client: g.client_name }))) return
    setBusy(true)
    setErr(null)
    try {
      const { error } = await api.POST(
        '/ingest-connectors/{connector_id}/oauth-grants/{grant_id}/revoke',
        {
          params: {
            header: workspaceHeader(),
            path: { connector_id: connectorId, grant_id: g.id },
          },
        },
      )
      if (error) setErr(errMessage(error))
      setTick((n) => n + 1)
    } catch (e) {
      setErr(thrownMessage(e))
    } finally {
      setBusy(false)
    }
  }

  if (grants === null) return <p className="hint">{t('common.loading')}</p>
  const active = grants.filter((g) => !g.revoked_at)
  const revoked = grants.filter((g) => g.revoked_at)

  return (
    <div className="ingest__grants">
      {/* One line when there is nothing to list: the title and the empty
          state read as a sentence, not as a heading over a blank block. */}
      <p className="ingest__taglist">
        <span className="muted">{t('ingestConnectors.grantsTitle')}:</span>
        {active.length === 0 && <span className="hint">{t('ingestConnectors.grantsEmpty')}</span>}
      </p>
      {err && (
        <p className="err" role="alert">
          {err}
        </p>
      )}
      {active.length > 0 && (
        <ul className="list">
          {active.map((g) => (
            <li key={g.id}>
              <span>
                {t('ingestConnectors.grantLine', {
                  client: g.client_name,
                  target: g.redirect_target,
                  approved: new Date(g.approved_at).toLocaleDateString(),
                })}
              </span>{' '}
              <span className="muted">
                {g.last_used_at
                  ? t('ingestConnectors.grantLastUsed', {
                      when: new Date(g.last_used_at).toLocaleString(),
                    })
                  : t('ingestConnectors.grantNeverUsed')}
              </span>{' '}
              <button
                type="button"
                className="btn--sm btn--danger"
                disabled={busy}
                onClick={() => void onRevoke(g)}
              >
                {t('ingestConnectors.grantRevoke')}
              </button>
            </li>
          ))}
        </ul>
      )}
      {revoked.length > 0 && (
        <label className="row">
          <input
            type="checkbox"
            checked={showRevoked}
            onChange={(e) => setShowRevoked(e.target.checked)}
          />
          {t('ingestConnectors.showRevokedGrants')}
        </label>
      )}
      {showRevoked && revoked.length > 0 && (
        <ul className="list muted">
          {revoked.map((g) => (
            <li key={g.id}>
              {t('ingestConnectors.grantLine', {
                client: g.client_name,
                target: g.redirect_target,
                approved: new Date(g.approved_at).toLocaleDateString(),
              })}{' '}
              <em>
                {t('ingestConnectors.grantRevoked', {
                  when: new Date(g.revoked_at ?? g.approved_at).toLocaleString(),
                })}
              </em>
            </li>
          ))}
        </ul>
      )}
    </div>
  )
}
