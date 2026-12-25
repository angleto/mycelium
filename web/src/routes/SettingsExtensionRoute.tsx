import { useCallback, useEffect, useMemo, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { DeviceRequest } from '../components/DeviceRequest'
import { EXTENSION_PACKAGE_DIR, type ExtensionRelease } from '../shared'
import {
  type Assistant,
  EXTENSION_PROVIDER,
  type Scope,
  aiApi,
} from '../lib/aiAssistants'
import { buildCommandsFor, loadRelease } from '../lib/extensionPackage'

// Settings -> Browser extension.
//
// A fourth scope alongside Account, Workspace and Platform, and it is a
// real one rather than a drawer: this page is about THIS BROWSER. Which
// browser holds a credential is not a property of you (it does not follow
// you to another machine), not a property of the workspace (the workspace
// does not care where you read it from), and not a property of the
// deployment. That is also why "Disconnect" in the extension and "Revoke"
// here are different acts, and the page says so instead of leaving the
// difference to be discovered.
//
// Available to everyone. Installing a browser extension is not an
// administrative act, and gating it behind elevation would mean the only
// people who could use the product's fastest surface are the ones who
// happen to run the deployment.
//
// ONE page, reached two ways: a person clicking through Settings, and the
// extension opening it with ``?code=``. A second "consent page" would be a
// second place the disclosure lives, and the one that drifts is always the
// one nobody opens by hand.
//
// WHAT THIS PAGE NO LONGER DOES, because it is the interesting half. It
// used to mint the credential itself and push it into the extension over
// Chrome's messaging. Three things came with that and all three are gone:
// a credential that existed before anyone knew the extension would take it
// (so a failed handover left one live and unheld), a request that lived in
// the query string (so any redirect could destroy it, and the login
// redirect did), and a standing right for this origin to send messages to
// an extension. The page now only ANSWERS: the server holds the request,
// and the extension collects what it was granted by asking.

// The store listing is a property of the PRODUCT, not of a deployment:
// there is one item, and every deployment's users install the same one.
// Null until it is published, and the page then tells the truth about
// that rather than linking somewhere that 404s.
const STORE_URL: string | null = null

export function SettingsExtensionRoute() {
  const { t } = useTranslation()
  const [catalog, setCatalog] = useState<Scope[]>([])
  const [connections, setConnections] = useState<Assistant[] | null>(null)
  const [err, setErr] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  // undefined while the probe is in flight. The two settled answers put
  // opposite instructions on the screen, so rendering either one early
  // would show a reader steps for the wrong path and then swap them.
  const [release, setRelease] = useState<ExtensionRelease | null | undefined>(undefined)

  const reload = useCallback(async () => {
    try {
      const rows = await aiApi.list()
      setConnections(rows.filter((a) => a.provider === EXTENSION_PROVIDER))
    } catch (e) {
      setErr(e instanceof Error ? e.message : String(e))
      setConnections([])
    }
  }, [])

  useEffect(() => {
    let live = true
    void (async () => {
      const found = await loadRelease()
      if (live) setRelease(found)
    })()
    return () => {
      live = false
    }
  }, [])

  useEffect(() => {
    let live = true
    void (async () => {
      await reload()
      try {
        const rows = await aiApi.scopeCatalog()
        if (live) setCatalog(rows)
      } catch {
        // The grant is disclosed from the catalogue so its wording
        // cannot drift from what each key actually permits. Losing it is
        // not fatal: the list below falls back to the bare keys, which
        // is less friendly and still true.
        if (live) setCatalog([])
      }
    })()
    return () => {
      live = false
    }
  }, [reload])

  const buildCommands = useMemo(() => buildCommandsFor(window.location.origin), [])

  // What the SERVER says it will grant for a request, decorated with the
  // catalogue's wording. Not a list in this bundle: the page that discloses
  // and the code that mints must not be able to disagree, and the only way
  // to guarantee that is to render the minting side's answer.
  const wording = useMemo(() => new Map(catalog.map((s) => [s.key, s])), [catalog])

  async function onRevoke(a: Assistant) {
    setBusy(true)
    setErr(null)
    try {
      await aiApi.remove(a.id)
      setNotice(t('ext.connections.revoked'))
      await reload()
    } catch (e) {
      setErr(e instanceof Error ? e.message : String(e))
    } finally {
      setBusy(false)
    }
  }

  return (
    <>
      <section className="card">
        <h2>{t('ext.title')}</h2>
        <p className="muted">{t('ext.intro')}</p>
      </section>

      <section className="card">
        <h2>{t('ext.install.title')}</h2>
        {STORE_URL ? (
          <p>
            <a href={STORE_URL} target="_blank" rel="noreferrer noopener">
              {t('ext.install.store')}
            </a>
          </p>
        ) : release === undefined ? null : release ? (
          <>
            <p className="muted">{t('ext.install.packaged', { origin: release.origin })}</p>
            <p>
              <a href={`${EXTENSION_PACKAGE_DIR}${release.zip}`} download>
                {t('ext.install.download', { version: release.versionName })}
              </a>
            </p>
            <p className="hint ext__checksum">
              {t('ext.install.checksum')} {release.sha256}
            </p>
            <ol>
              <li>{t('ext.install.unzip')}</li>
              <li>{t('ext.install.devMode')}</li>
              <li>{t('ext.install.loadUnzipped')}</li>
              <li>{t('ext.install.connect')}</li>
            </ol>
          </>
        ) : (
          <>
            <p className="muted">{t('ext.install.unpublished')}</p>
            <pre className="ext__commands">{buildCommands}</pre>
            <p className="hint">{t('ext.install.buildHint')}</p>
            <ol>
              <li>{t('ext.install.devMode')}</li>
              <li>{t('ext.install.loadBuilt')}</li>
              <li>{t('ext.install.connect')}</li>
            </ol>
          </>
        )}
        <p className="hint">{t('ext.install.chromeOnly')}</p>
      </section>

      <section className="card">
        <h2>{t('ext.connect.title')}</h2>
        <DeviceRequest
          client="extension"
          start={t('ext.connect.startFromExtension')}
          asking={t('ext.connect.asking')}
          startAgain={t('ext.connect.startAgain')}
          // Nothing was minted by the click. The extension is still asking,
          // and what it collects is created by that call, which is why this
          // says "approved" and not "connected".
          approved={t('ext.connect.approved')}
          denied={t('ext.connect.denied')}
          approve={t('ext.connect.approve')}
          onApproved={() => void reload()}
          grant={(pending) => (
            <>
              <p className="muted">{t('ext.connect.grantIntro')}</p>
              <ul className="ext__scopes">
                {pending.scope.map((key) => (
                  <li key={key}>
                    <code>{key}</code>
                    {wording.has(key) ? (
                      <span className="muted">: {wording.get(key)?.description}</span>
                    ) : null}
                  </li>
                ))}
              </ul>
              <p className="hint">{t('ext.connect.reach')}</p>
              <p className="hint">{t('ext.connect.notGranted')}</p>
              <p className="hint">{t('ext.connect.lifetime')}</p>
            </>
          )}
        />
      </section>

      <section className="card">
        <h2>{t('ext.connections.title')}</h2>
        <p className="muted">{t('ext.connections.help')}</p>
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
        {connections === null && <p className="hint">{t('common.loading')}</p>}
        {connections !== null && connections.length === 0 && (
          <p className="hint">{t('ext.connections.empty')}</p>
        )}
        {connections !== null && connections.length > 0 && (
          <ul className="ext__list">
            {connections.map((a) => (
              <li key={a.id}>
                <span>{a.label}</span>{' '}
                <code className="muted">{a.token_prefix ?? t('common.dashEmpty')}</code>{' '}
                {!a.is_active && <span className="muted">{t('ext.connections.paused')}</span>}
                <button type="button" disabled={busy} onClick={() => void onRevoke(a)}>
                  {t('ext.connections.revoke')}
                </button>
              </li>
            ))}
          </ul>
        )}
      </section>

      <section className="card">
        <h2>{t('ext.limits.title')}</h2>
        <ul>
          <li>{t('ext.limits.profile')}</li>
          <li>{t('ext.limits.disconnect')}</li>
          <li>{t('ext.limits.workspace')}</li>
        </ul>
      </section>
    </>
  )
}
