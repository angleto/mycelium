import { createHash, createPrivateKey, sign } from 'node:crypto'
import { readFileSync, writeFileSync } from 'node:fs'
import type { CDPSession, Page } from '@playwright/test'

// The e2e person's passkeys (docs/adr/0112). Every write reserved to a
// person is refused with 403 step_up.required until one of their passkeys
// signs for it, so the suite's person holds two, registered once per run by
// global-setup.ts through the app's own flow:
//
// - the BROWSER passkey lives in a virtual authenticator that the page
//   fixture (fixtures.ts) adds to every page, so the web client's step-up
//   (stepUpThenResend in src/api/client.ts) runs as it does for a person;
// - the SEEDING passkey signs here, in Node, for the specs that seed state
//   through the API with the person's bearer (api.ts, withStepUp).
//
// Two passkeys rather than one because the server refuses an assertion whose
// signature counter does not move past the last one it saw for that passkey,
// and the counter of a key used from two places at once cannot be kept in
// order. Each key's counter is carried in the state file between pages and
// between seeding calls; the suite runs with one worker, so nothing writes
// that file concurrently.

/** Where global-setup.ts left the passkeys' state for the workers. */
export const PASSKEY_FILE_ENV = 'MYCELIUM_E2E_PASSKEY_FILE'

/** A credential as the virtual authenticator takes and returns it. Binary
 *  fields are standard base64, as the protocol sends them. */
export interface VirtualCredential {
  credentialId: string
  isResidentCredential: boolean
  rpId: string
  privateKey: string
  userHandle?: string
  signCount: number
}

export interface PasskeyState {
  /** The page origin the passkeys were registered from: the server's
   *  frontend_base_url, which an assertion's client data must name. */
  origin: string
  browser: VirtualCredential
  seeding: VirtualCredential
}

/** A virtual authenticator that answers every ceremony at once, as a
 *  platform authenticator whose person is present and verified. */
export const AUTHENTICATOR = {
  protocol: 'ctap2',
  transport: 'internal',
  hasResidentKey: true,
  hasUserVerification: true,
  isUserVerified: true,
  automaticPresenceSimulation: true,
} as const

function statePath(): string {
  const path = process.env[PASSKEY_FILE_ENV]
  if (!path) throw new Error(`${PASSKEY_FILE_ENV} is not set: global-setup.ts did not register the e2e passkeys`)
  return path
}

function readState(): PasskeyState {
  return JSON.parse(readFileSync(statePath(), 'utf8')) as PasskeyState
}

function writeState(state: PasskeyState): void {
  writeFileSync(statePath(), JSON.stringify(state), { mode: 0o600 })
}

export function saveState(path: string, state: PasskeyState): void {
  writeFileSync(path, JSON.stringify(state), { mode: 0o600 })
}

function b64urlFromStd(s: string): string {
  return s.replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '')
}

function b64url(buf: Buffer): string {
  return b64urlFromStd(buf.toString('base64'))
}

/** Add a virtual authenticator to ``page``. With ``credential`` it holds
 *  that passkey; without, it is empty and creates one on request. */
export async function addAuthenticator(
  page: Page,
  credential?: VirtualCredential,
): Promise<{ cdp: CDPSession; authenticatorId: string }> {
  const cdp = await page.context().newCDPSession(page)
  await cdp.send('WebAuthn.enable', { enableUI: false })
  const { authenticatorId } = await cdp.send('WebAuthn.addVirtualAuthenticator', {
    options: AUTHENTICATOR,
  })
  if (credential) await cdp.send('WebAuthn.addCredential', { authenticatorId, credential })
  return { cdp, authenticatorId }
}

/** Give ``page`` the e2e person's browser passkey. The returned function
 *  carries the counter the page left it at to the next page. */
export async function attachBrowserPasskey(page: Page): Promise<() => Promise<void>> {
  const { cdp, authenticatorId } = await addAuthenticator(page, readState().browser)
  return async () => {
    try {
      const { credentials } = await cdp.send('WebAuthn.getCredentials', { authenticatorId })
      const now = readState()
      const used = credentials.find((c) => c.credentialId === now.browser.credentialId)
      if (used && used.signCount > now.browser.signCount) {
        writeState({ ...now, browser: { ...now.browser, signCount: used.signCount } })
      }
    } catch {
      // The page is gone (a test that closed it): it signed nothing since
      // the last read, or nothing this file could still learn.
    }
  }
}

/** Sign a step-up's options with the seeding passkey, as
 *  ``navigator.credentials.get`` would answer them on the person's page:
 *  the assertion ``POST /step-up/{id}/approve`` takes. */
export function signWithSeedingPasskey(options: Record<string, unknown>): Record<string, unknown> {
  const state = readState()
  const key = state.seeding
  const signCount = key.signCount + 1
  writeState({ ...state, seeding: { ...key, signCount } })

  const rpId = (options.rpId as string | undefined) ?? key.rpId
  // Flags: user present (0x01) and user verified (0x04).
  const counter = Buffer.alloc(4)
  counter.writeUInt32BE(signCount)
  const authenticatorData = Buffer.concat([
    createHash('sha256').update(rpId).digest(),
    Buffer.from([0x05]),
    counter,
  ])
  const clientDataJSON = Buffer.from(
    JSON.stringify({
      type: 'webauthn.get',
      challenge: options.challenge as string,
      origin: state.origin,
      crossOrigin: false,
    }),
  )
  const privateKey = createPrivateKey({
    key: Buffer.from(key.privateKey, 'base64'),
    format: 'der',
    type: 'pkcs8',
  })
  const signature = sign(
    'sha256',
    Buffer.concat([authenticatorData, createHash('sha256').update(clientDataJSON).digest()]),
    privateKey,
  )
  const id = b64urlFromStd(key.credentialId)
  return {
    id,
    rawId: id,
    type: 'public-key',
    response: {
      clientDataJSON: b64url(clientDataJSON),
      authenticatorData: b64url(authenticatorData),
      signature: b64url(signature),
    },
  }
}

/** ``navigator.credentials.create`` in ``page`` over the options of
 *  ``POST /passkeys/begin``; the credential as ``POST /passkeys`` takes it.
 *  The conversion mirrors src/lib/webauthn.ts, which the e2e project does
 *  not compile. */
export async function createInPage(
  page: Page,
  options: Record<string, unknown>,
): Promise<Record<string, unknown>> {
  return page.evaluate(async (opts) => {
    const fromB64url = (s: string) => {
      const b64 = s.replace(/-/g, '+').replace(/_/g, '/')
      const bin = atob(b64 + '='.repeat((4 - (b64.length % 4)) % 4))
      return Uint8Array.from(bin, (c) => c.charCodeAt(0))
    }
    const toB64url = (buf: ArrayBuffer) =>
      btoa(String.fromCharCode(...new Uint8Array(buf)))
        .replace(/\+/g, '-')
        .replace(/\//g, '_')
        .replace(/=+$/, '')
    const o = opts as Record<string, unknown>
    const user = o.user as { id: string; name: string; displayName: string }
    const exclude = (o.excludeCredentials as { type: 'public-key'; id: string }[] | undefined) ?? []
    const publicKey = {
      ...o,
      challenge: fromB64url(o.challenge as string),
      user: { ...user, id: fromB64url(user.id) },
      excludeCredentials: exclude.map((d) => ({ ...d, id: fromB64url(d.id) })),
    } as unknown as PublicKeyCredentialCreationOptions
    const cred = (await navigator.credentials.create({ publicKey })) as PublicKeyCredential
    const response = cred.response as AuthenticatorAttestationResponse
    return {
      id: cred.id,
      rawId: toB64url(cred.rawId),
      type: cred.type,
      response: {
        clientDataJSON: toB64url(response.clientDataJSON),
        attestationObject: toB64url(response.attestationObject),
      },
    }
  }, options)
}

/** ``navigator.credentials.get`` in ``page`` over a step-up's options; the
 *  assertion ``POST /step-up/{id}/approve`` takes. */
export async function signInPage(
  page: Page,
  options: Record<string, unknown>,
): Promise<Record<string, unknown>> {
  return page.evaluate(async (opts) => {
    const fromB64url = (s: string) => {
      const b64 = s.replace(/-/g, '+').replace(/_/g, '/')
      const bin = atob(b64 + '='.repeat((4 - (b64.length % 4)) % 4))
      return Uint8Array.from(bin, (c) => c.charCodeAt(0))
    }
    const toB64url = (buf: ArrayBuffer) =>
      btoa(String.fromCharCode(...new Uint8Array(buf)))
        .replace(/\+/g, '-')
        .replace(/\//g, '_')
        .replace(/=+$/, '')
    const o = opts as Record<string, unknown>
    const allow = (o.allowCredentials as { type: 'public-key'; id: string }[] | undefined) ?? []
    const publicKey = {
      ...o,
      challenge: fromB64url(o.challenge as string),
      allowCredentials: allow.map((d) => ({ ...d, id: fromB64url(d.id) })),
    } as unknown as PublicKeyCredentialRequestOptions
    const cred = (await navigator.credentials.get({ publicKey })) as PublicKeyCredential
    const response = cred.response as AuthenticatorAssertionResponse
    return {
      id: cred.id,
      rawId: toB64url(cred.rawId),
      type: cred.type,
      response: {
        clientDataJSON: toB64url(response.clientDataJSON),
        authenticatorData: toB64url(response.authenticatorData),
        signature: toB64url(response.signature),
      },
    }
  }, options)
}
