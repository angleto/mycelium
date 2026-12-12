import { request as pwRequest, type APIRequestContext, type APIResponse } from '@playwright/test'
import { E2E_EMAIL as EMAIL, E2E_PASSWORD as PASSWORD } from './global-setup'
import { signWithSeedingPasskey } from './passkey'

// Direct API access for specs that need to SEED state (a task with a known
// description, a note part, an invoice) rather than click it into being.
//
// The base URL is configurable and defaults to the port CI uses. It used to
// be the literal ``http://localhost:8000``, repeated at five call sites, and
// that made every seeding spec silently undebuggable on a machine where
// 8000 belongs to another project: the request reaches the WRONG server (or
// hangs), and the spec dies of a 45s timeout with a blank screenshot and no
// hint that the port was the problem. Point MYCELIUM_E2E_API_URL at the API
// under test and the suite follows.
export const API_BASE = process.env.MYCELIUM_E2E_API_URL ?? 'http://localhost:8000'

export interface AuthedApi {
  ctx: APIRequestContext
  /** Authorization + workspace + JSON content type, ready to spread. */
  headers: Record<string, string>
  token: string
  workspaceId: string
}

type FetchOptions = NonNullable<Parameters<APIRequestContext['fetch']>[1]>

const WRITES: Record<string, string> = { post: 'POST', put: 'PUT', patch: 'PATCH', delete: 'DELETE' }

/** ``ctx`` with the person's step-up done for it (docs/adr/0112): a write
 *  refused with 403 ``step_up.required`` is signed with the e2e person's
 *  seeding passkey (passkey.ts), approved, and sent again naming the
 *  approval, as the web client does in the browser. Every other answer
 *  comes back as it was.
 *
 *  ``prefix`` is what stands before the API's own paths in the URLs
 *  ``ctx`` is given: empty for a context on the API itself, ``/api`` for a
 *  page's ``request``, which goes through the dev server's proxy. */
export function withStepUp(ctx: APIRequestContext, prefix = ''): APIRequestContext {
  const send = async (method: string, url: string, options: FetchOptions = {}): Promise<APIResponse> => {
    const first = await ctx.fetch(url, { ...options, method })
    if (first.status() !== 403) return first
    let refusal: { code?: string; params?: { step_up_id?: string; options?: Record<string, unknown> } }
    try {
      refusal = await first.json()
    } catch {
      return first
    }
    const stepUpId = refusal.params?.step_up_id
    if (refusal.code !== 'step_up.required' || !stepUpId || !refusal.params?.options) return first
    const headers = (options.headers ?? {}) as Record<string, string>
    const auth = Object.entries(headers).find(([k]) => k.toLowerCase() === 'authorization')
    const approved = await ctx.post(`${prefix}/step-up/${stepUpId}/approve`, {
      headers: auth ? { [auth[0]]: auth[1] } : {},
      data: { assertion: signWithSeedingPasskey(refusal.params.options) },
    })
    if (!approved.ok()) {
      throw new Error(
        `step-up of ${method} ${url} not approved: ${approved.status()} ${await approved.text()}`,
      )
    }
    return ctx.fetch(url, {
      ...options,
      method,
      headers: { ...headers, 'X-Mycelium-Step-Up': stepUpId },
    })
  }
  return new Proxy(ctx, {
    get(target, prop) {
      if (typeof prop === 'string' && prop in WRITES) {
        return (url: string, options?: FetchOptions) => send(WRITES[prop], url, options)
      }
      const value = Reflect.get(target, prop)
      return typeof value === 'function' ? value.bind(target) : value
    },
  })
}

/** Log in as the E2E admin and resolve their first workspace. The caller
 * owns the returned context and must ``dispose()`` it. Its writes go
 * through the person's step-up (``withStepUp``). */
export async function authedApi(
  extraHeaders: Record<string, string> = {},
): Promise<AuthedApi> {
  const ctx = await pwRequest.newContext({ baseURL: API_BASE })
  const auth = await (
    await ctx.post('/auth/login', { data: { email: EMAIL, password: PASSWORD } })
  ).json()
  const token = auth.token as string
  const ws = (await (
    await ctx.get('/workspaces', { headers: { Authorization: `Bearer ${token}` } })
  ).json()) as { id: string; name: string; status: string }[]
  // The workspace the APP will be in, not merely the first row.
  //
  // This used to be `ws[0]`, which silently agreed with the SPA only
  // because the SPA also took the first row. It no longer does: landing
  // a fresh login inside an ARCHIVED workspace was a bug, so
  // `establishSession` now prefers the first ACTIVE one (see
  // src/lib/workspaceChoice.ts, `initialWorkspaceId`). The rule is
  // mirrored rather than imported because the e2e project does not
  // compile src/.
  //
  // Get this wrong and a spec seeds a task, an invoice or a client into
  // a workspace the browser is not in: nothing errors, the seeded row
  // is simply never rendered, and the spec dies of a timeout on a page
  // that looks fine. Archived leftovers accumulate in a long-lived e2e
  // database (each focus-isolation run archives two), and they sort
  // before "Personal".
  const home = ws.find((w) => w.status !== 'archived') ?? ws[0]
  const workspaceId = home.id
  return {
    ctx: withStepUp(ctx),
    headers: {
      Authorization: `Bearer ${token}`,
      'X-Workspace-Id': workspaceId,
      'Content-Type': 'application/json',
      ...extraHeaders,
    },
    token,
    workspaceId,
  }
}
