import { execFileSync } from 'node:child_process'
import { mkdtempSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { dirname, join, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'
import { chromium, request as pwRequest, type FullConfig } from '@playwright/test'
import {
  PASSKEY_FILE_ENV,
  addAuthenticator,
  createInPage,
  saveState,
  signInPage,
  type VirtualCredential,
} from './passkey'

// Idempotent E2E admin bootstrap. Decouples the suite from any
// external DB seeding and keeps zero personal data in the repo: it
// ensures a neutral admin (E2E_EMAIL/E2E_PASSWORD) exists via the
// same service-path bootstrap production uses
// (mycelium_core.bootstrap_admin sets is_admin=True; an existing user is
// left untouched, so re-runs are safe). It targets the SAME database
// the externally-run test uvicorn serves; the defaults match
// deploy/local + conftest + ci.yml (well-known local test fixtures,
// not secrets). Fails loudly (throws) if the admin cannot be ensured.
//
// It then gives the admin the two passkeys the suite signs its reserved
// writes with (see passkey.ts), registered through the app's own flow.
export const E2E_EMAIL = 'e2e-admin@example.com'
export const E2E_PASSWORD = 'E2eAdminPw123'

const API_BASE = process.env.MYCELIUM_E2E_API_URL ?? 'http://localhost:8000'

// The private keys of the passkeys a previous run registered went with that
// run, and with none of them in hand no further passkey can be added (a
// second one needs one the person holds, docs/adr/0112). The e2e admin's
// passkeys, and the acts they left waiting, are dropped from the test
// database here, through the same service-path session the bootstrap uses.
const FORGET_PASSKEYS = `
import asyncio, os
from sqlalchemy import delete, select
from mycelium_core.db import admin_session
from mycelium_core.models.passkey import Passkey, PasskeyChallenge, StepUp
from mycelium_core.models.user import User

async def main() -> None:
    async with admin_session() as s:
        uid = (await s.execute(
            select(User.id).where(User.email == os.environ["MYCELIUM_ADMIN_EMAIL"])
        )).scalar_one()
        for model in (StepUp, PasskeyChallenge, Passkey):
            await s.execute(delete(model).where(model.user_id == uid))

asyncio.run(main())
`

/** Returns the suite's teardown, which drops the passkeys' private keys
 *  this run left on disk. */
export default async function globalSetup(config: FullConfig): Promise<() => void> {
  const repoRoot = resolve(dirname(fileURLToPath(import.meta.url)), '..', '..')
  const env = {
    ...process.env,
    MYCELIUM_ADMIN_EMAIL: E2E_EMAIL,
    MYCELIUM_ADMIN_PASSWORD: E2E_PASSWORD,
    MYCELIUM_DATABASE_URL:
      process.env.MYCELIUM_DATABASE_URL ??
      'postgresql+asyncpg://mycelium_app:mycelium_app@localhost:5432/mycelium',
    MYCELIUM_JWT_SECRET:
      process.env.MYCELIUM_JWT_SECRET ?? 'local-dev-only-secret-min-32-bytes-aaaa',
    MYCELIUM_SECRET_KEY:
      process.env.MYCELIUM_SECRET_KEY ??
      'AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=',
  }
  execFileSync('uv', ['run', 'python', '-m', 'mycelium_core.bootstrap_admin'], {
    cwd: repoRoot,
    env,
    stdio: 'inherit',
  })
  execFileSync('uv', ['run', 'python', '-c', FORGET_PASSKEYS], {
    cwd: repoRoot,
    env,
    stdio: 'inherit',
  })
  const baseURL = config.projects[0]?.use.baseURL
  if (!baseURL) throw new Error('the e2e project names no baseURL')
  const dir = mkdtempSync(join(tmpdir(), 'mycelium-e2e-'))
  try {
    await registerPasskeys(baseURL, join(dir, 'passkeys.json'))
  } catch (err) {
    rmSync(dir, { recursive: true, force: true })
    throw err
  }
  return () => rmSync(dir, { recursive: true, force: true })
}

type Json = Record<string, unknown>

function b64urlOf(std: string): string {
  return std.replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '')
}

/** Register the browser passkey and the seeding passkey for the e2e admin,
 *  from a page at the app's origin, and leave their keys where the workers
 *  find them: ``path``, named in PASSKEY_FILE_ENV. */
async function registerPasskeys(baseURL: string, path: string): Promise<void> {
  const origin = new URL(baseURL).origin
  const hostname = new URL(baseURL).hostname
  const api = await pwRequest.newContext({ baseURL: API_BASE })
  const browser = await chromium.launch()
  try {
    const login = await api.post('/auth/login', {
      data: { email: E2E_EMAIL, password: E2E_PASSWORD },
    })
    if (!login.ok()) throw new Error(`e2e login failed: ${login.status()} ${await login.text()}`)
    const bearer = { Authorization: `Bearer ${((await login.json()) as { token: string }).token}` }

    const page = await (await browser.newContext()).newPage()
    await page.goto(baseURL)
    let authenticator = await addAuthenticator(page)

    /** The passkey ``id`` as the current authenticator holds it. */
    const held = async (id: string): Promise<VirtualCredential> => {
      const { cdp, authenticatorId } = authenticator
      const { credentials } = await cdp.send('WebAuthn.getCredentials', { authenticatorId })
      const c = credentials.find((x) => b64urlOf(x.credentialId) === id)
      if (!c) throw new Error(`the virtual authenticator does not hold passkey ${id}`)
      return {
        credentialId: c.credentialId,
        isResidentCredential: c.isResidentCredential,
        rpId: c.rpId ?? hostname,
        privateKey: c.privateKey,
        userHandle: c.userHandle,
        signCount: c.signCount,
      }
    }

    /** Ask for a new passkey's options; the second one is asked for in a
     *  request the first one approved. */
    const begin = async (): Promise<{ challenge_id: string; options: Json }> => {
      const data = { password: E2E_PASSWORD }
      let begun = await api.post('/passkeys/begin', { headers: bearer, data })
      if (begun.status() === 403) {
        const refusal = (await begun.json()) as { code?: string; params?: Json }
        if (refusal.code !== 'step_up.required') {
          throw new Error(`passkey begin refused: ${JSON.stringify(refusal)}`)
        }
        const stepUpId = refusal.params?.step_up_id as string
        const assertion = await signInPage(page, refusal.params?.options as Json)
        const approved = await api.post(`/step-up/${stepUpId}/approve`, {
          headers: bearer,
          data: { assertion },
        })
        if (!approved.ok()) {
          throw new Error(`step-up approval refused: ${approved.status()} ${await approved.text()}`)
        }
        begun = await api.post('/passkeys/begin', {
          headers: { ...bearer, 'X-Mycelium-Step-Up': stepUpId },
          data,
        })
      }
      if (!begun.ok()) throw new Error(`passkey begin failed: ${begun.status()} ${await begun.text()}`)
      const out = (await begun.json()) as { challenge_id: string; options: Json }
      const rpId = (out.options.rp as { id?: string } | undefined)?.id
      if (rpId !== hostname) {
        // The server's relying party is its frontend_base_url: it has to be
        // the origin the browser is pointed at, or no passkey made here
        // would ever be accepted.
        throw new Error(
          `the API's passkey RP ID is ${rpId}, the e2e page is on ${origin}: ` +
            'point MYCELIUM_FRONTEND_BASE_URL of the API under test at MYCELIUM_E2E_BASE_URL',
        )
      }
      return out
    }

    /** Create the passkey in the current authenticator and store it. */
    const complete = async (challenge_id: string, options: Json, name: string): Promise<string> => {
      const credential = await createInPage(page, options)
      const stored = await api.post('/passkeys', {
        headers: bearer,
        data: { challenge_id, name, credential },
      })
      if (!stored.ok()) {
        throw new Error(`passkey registration failed: ${stored.status()} ${await stored.text()}`)
      }
      return credential.rawId as string
    }

    const first = await begin()
    const browserId = await complete(first.challenge_id, first.options, 'e2e browser')
    const second = await begin()
    // An authenticator that holds one of the person's passkeys refuses to
    // make another (the options exclude it), so the seeding passkey is made
    // in an authenticator of its own, once the first has signed its last.
    const browserKey = await held(browserId)
    await authenticator.cdp.send('WebAuthn.removeVirtualAuthenticator', {
      authenticatorId: authenticator.authenticatorId,
    })
    authenticator = await addAuthenticator(page)
    const seedingId = await complete(second.challenge_id, second.options, 'e2e seeding')
    const seedingKey = await held(seedingId)

    saveState(path, { origin, browser: browserKey, seeding: seedingKey })
    // Workers inherit the environment global setup leaves behind.
    process.env[PASSKEY_FILE_ENV] = path
  } finally {
    await browser.close()
    await api.dispose()
  }
}
