import { type FormEvent, useEffect, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { useSearchParams } from 'react-router-dom'
import {
  type IngestConnector,
  type IngestConsentTarget,
  type OAuthConsent,
  type ProjectTag,
  type Scope,
  aiApi,
  oauthApi,
} from '../lib/aiAssistants'
import { useMyWorkspace } from '../auth/useMyWorkspace'
import { currentUserId } from '../auth/session'
import { ScopePicker } from '../components/ScopePicker'
import { type ScopeSelection, selectedKeys, selectionOf } from '../lib/scopeSelection'
import { fmtClock } from '../lib/tz'

// The OAuth consent page (ADR-0069): the only thing standing between a
// registered client and a credential.
//
// An MCP host sends the browser here from ``/authorize`` with an opaque
// ``?request=``. The route sits behind the login guard, which carries the
// query through the login form, so a person who was not signed in comes back
// to the same request. Everything shown is read from the SERVER's copy of
// the request, never from this URL: the page cannot be told a different
// client or redirect than the one the code will go to.
//
// What the page must make impossible to miss is WHERE the code goes. The
// client's name is whatever its registrant typed and can impersonate
// anybody; the redirect target (scheme and host: ``https://claude.ai``,
// ``cursor://anysphere.cursor-mcp``) cannot be faked, so it is the largest
// thing on the card. The scheme is shown too because a native app's scheme
// is the whole of its identity. The workspace is shown because the assistant is created in the
// one that is active, and the header switcher is how to change it before
// approving.
//
// Approve and Deny are JSON calls carrying the SPA's bearer, not form posts:
// a page on another origin cannot make the browser attach that bearer, which
// is what keeps this from being forged. The server answers with the URL to
// go to next (the client's redirect URI with a code, or with
// ``error=access_denied``); this page navigates there and does not parse it.
//
// A request for the ``ingest`` purpose (ADR-0091) asks for something else:
// not an assistant with a scope, but tokens that deliver notes and tasks
// through ONE inbound connector. So the label and the scope picker give way
// to a connector picker: one of the person's own connectors in this
// workspace, or a new one named here. Only the person's own, because a
// connector writes as the person it belongs to and the grant would deliver
// in their name; the server refuses any other at approve, so the filter here
// is what the page offers, not what protects it.

type Navigate = (url: string) => void

/** ``https://claude.ai`` -> ``claude.ai``; ``com.example.app:`` stays whole. */
function targetHost(target: string): string {
  const i = target.indexOf('://')
  return i >= 0 ? target.slice(i + 3) : target
}

const leave: Navigate = (url) => window.location.assign(url)

/** The connector picker's value for "create a new connector". Not a UUID,
 *  so it can never collide with a connector id. */
const NEW = 'new'

export function OAuthConsentRoute({ navigate = leave }: { navigate?: Navigate }) {
  const { t } = useTranslation()
  const [params] = useSearchParams()
  const requestId = params.get('request') ?? ''
  const { ws } = useMyWorkspace()

  // Tagged with the id it answers, so a stale answer for another request
  // can never be rendered under this one.
  const [loaded, setLoaded] = useState<{ id: string; value: OAuthConsent | null } | null>(null)
  const [catalog, setCatalog] = useState<Scope[] | null>(null)
  const [connectors, setConnectors] = useState<IngestConnector[]>([])
  const [projects, setProjects] = useState<ProjectTag[]>([])
  // '' = nothing chosen yet, NEW = the "new connector" option, else an id.
  const [connectorChoice, setConnectorChoice] = useState('')
  const [newName, setNewName] = useState('')
  const [newProject, setNewProject] = useState('')
  const [label, setLabel] = useState('')
  const [perms, setPerms] = useState<ScopeSelection>({})
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState<string | null>(null)

  useEffect(() => {
    if (!requestId) return
    let live = true
    void (async () => {
      try {
        const consent = await oauthApi.consent(requestId)
        if (consent.purpose === 'ingest') {
          const [list, tags] = await Promise.all([
            oauthApi.ingestConnectors(),
            oauthApi.projects(),
          ])
          if (!live) return
          const me = currentUserId()
          const mine = list.filter((c) => !c.revoked_at && c.acting_user_id === me)
          setConnectors(mine)
          setProjects(tags)
          setConnectorChoice(mine.length === 1 ? mine[0].id : mine.length === 0 ? NEW : '')
          setNewName(consent.client_name.slice(0, 120))
          setLoaded({ id: requestId, value: consent })
          return
        }
        const scopes = await aiApi.scopeCatalog()
        if (!live) return
        setCatalog(scopes)
        // Not the client's name alone: that is whatever its registrant typed,
        // and the label is what the person will later read in their list of
        // credentials to decide what to revoke. The host the codes go to is
        // the part a registrant cannot choose.
        setLabel(
          t('oauthConsent.defaultLabel', {
            name: consent.client_name,
            host: targetHost(consent.redirect_target),
          }).slice(0, 255),
        )
        setPerms(selectionOf(scopes, consent.suggested_scope))
        setLoaded({ id: requestId, value: consent })
      } catch {
        // Every shape of "not a live request" is one answer from the server
        // (never existed, answered, expired), so the page says one thing.
        if (live) setLoaded({ id: requestId, value: null })
      }
    })()
    return () => {
      live = false
    }
  }, [requestId, t])

  const consent = loaded?.id === requestId ? loaded.value : undefined

  async function onApprove(e: FormEvent) {
    e.preventDefault()
    if (!consent) return
    if (consent.purpose === 'ingest') {
      const target = ingestTarget()
      if (!target) {
        setErr(t('oauthConsent.ingestPickConnector'))
        return
      }
      await answer(() => oauthApi.approveIngest(requestId, target))
      return
    }
    const scope = selectedKeys(catalog ?? [], perms)
    if (scope.length === 0) {
      setErr(t('aiAssistants.atLeastOnePerm'))
      return
    }
    await answer(() => oauthApi.approve(requestId, label.trim(), scope))
  }

  function ingestTarget(): IngestConsentTarget | null {
    if (connectorChoice === NEW) {
      const name = newName.trim()
      return name ? { kind: 'new', name, defaultProjectTagId: newProject || null } : null
    }
    return connectorChoice ? { kind: 'existing', connectorId: connectorChoice } : null
  }

  async function answer(send: () => Promise<{ redirect_url: string }>) {
    setBusy(true)
    setErr(null)
    try {
      const reply = await send()
      navigate(reply.redirect_url)
    } catch (ex) {
      setErr(ex instanceof Error ? ex.message : String(ex))
      setBusy(false)
    }
  }

  async function onDeny() {
    if (!consent) return
    await answer(() => oauthApi.deny(requestId))
  }

  if (!requestId || consent === null) {
    return (
      <section className="card">
        <h2>{t('oauthConsent.title')}</h2>
        <p className="muted">{t('oauthConsent.noRequest')}</p>
      </section>
    )
  }
  if (consent === undefined) {
    return (
      <section className="card">
        <h2>{t('oauthConsent.title')}</h2>
        <p className="hint">{t('common.loading')}</p>
      </section>
    )
  }

  return (
    <form className="card card--wide oauthconsent" onSubmit={(e) => void onApprove(e)}>
      <h2>{t('oauthConsent.title')}</h2>
      <p>
        {consent.purpose === 'ingest'
          ? t('oauthConsent.ingestAsking', { name: consent.client_name })
          : t('oauthConsent.asking', { name: consent.client_name })}
      </p>

      <p className="muted">{t('oauthConsent.sendsTo')}</p>
      <p className="oauthconsent__host" aria-label={t('oauthConsent.redirectHostLabel')}>
        {consent.redirect_target}
      </p>
      <p className="hint">
        <code>{consent.redirect_uri}</code>
      </p>
      <p className="hint">{t('oauthConsent.hostWarning')}</p>
      {consent.registration !== 'manual' && (
        <p className="hint">{t('oauthConsent.selfRegistered')}</p>
      )}

      <dl className="ext__facts">
        <dt>{t('oauthConsent.workspace')}</dt>
        <dd>{ws?.name ?? t('common.dashEmpty')}</dd>
        <dt>{t('oauthConsent.expiresAt')}</dt>
        <dd>{fmtClock(consent.expires_at)}</dd>
      </dl>
      <p className="hint">{t('oauthConsent.workspaceHint')}</p>

      {consent.purpose === 'ingest' ? (
        <>
          <p>{t('oauthConsent.ingestActsAsYou')}</p>
          <fieldset className="field">
            <legend>{t('oauthConsent.ingestConnectorLegend')}</legend>
            {connectors.length === 0 && (
              <p className="hint">{t('oauthConsent.ingestNoConnectors')}</p>
            )}
            {connectors.map((c) => (
              <label key={c.id} className="row">
                <input
                  type="radio"
                  name="connector"
                  value={c.id}
                  checked={connectorChoice === c.id}
                  onChange={() => setConnectorChoice(c.id)}
                />
                {c.name} <span className="muted">({c.source})</span>
              </label>
            ))}
            <label className="row">
              <input
                type="radio"
                name="connector"
                value={NEW}
                checked={connectorChoice === NEW}
                onChange={() => setConnectorChoice(NEW)}
              />
              {t('oauthConsent.ingestNewConnector')}
            </label>
            {connectorChoice === NEW && (
              <>
                <label className="aiform__full">
                  <span className="muted">{t('oauthConsent.ingestNewName')}</span>
                  <input
                    value={newName}
                    onChange={(e) => setNewName(e.target.value)}
                    required
                    minLength={1}
                    maxLength={120}
                  />
                </label>
                <label className="aiform__full">
                  <span className="muted">{t('oauthConsent.ingestNewProject')}</span>
                  <select value={newProject} onChange={(e) => setNewProject(e.target.value)}>
                    <option value="">{t('oauthConsent.ingestNoProject')}</option>
                    {projects.map((p) => (
                      <option key={p.id} value={p.id}>
                        {p.name}
                      </option>
                    ))}
                  </select>
                </label>
                <p className="hint">{t('oauthConsent.ingestNewProjectHint')}</p>
              </>
            )}
          </fieldset>
          <p className="hint">{t('oauthConsent.ingestRevokeHint')}</p>
        </>
      ) : (
        <>
          <label className="aiform__full">
            <span className="muted">{t('oauthConsent.labelLabel')}</span>
            <input
              value={label}
              onChange={(e) => setLabel(e.target.value)}
              required
              minLength={1}
              maxLength={255}
            />
          </label>

          <ScopePicker catalog={catalog} perms={perms} onChange={setPerms} />

          <p className="hint">{t('oauthConsent.revokeHint')}</p>
        </>
      )}
      {err && (
        <p className="err" role="alert">
          {err}
        </p>
      )}
      <div className="row aiform__actions">
        <button type="button" className="btn--ghost" disabled={busy} onClick={() => void onDeny()}>
          {t('oauthConsent.deny')}
        </button>
        <button
          type="submit"
          className="btn"
          disabled={busy || (consent.purpose === 'ingest' ? !ingestTarget() : !label.trim())}
        >
          {t('oauthConsent.approve')}
        </button>
      </div>
    </form>
  )
}
