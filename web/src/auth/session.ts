// Client session: JWT (user identity) + the active workspace id.
// Personal-first (ADR-0024): the workspace is NOT chosen at login; it
// is a per-request context switched in-app with no re-auth. The last
// active workspace is remembered so a returning user lands where they
// left off. Cached so the snapshot ref is stable for
// useSyncExternalStore.

export type Session = {
  token: string
  workspaceId: string
  // Long-lived rotating refresh token (90d server-side default).
  // Optional for backwards compat: a session minted before refresh
  // support shipped has none, and falls back to the legacy "log out
  // on 401" behaviour until the user next logs in.
  refreshToken?: string
}

const KEY = 'mycelium.session'
const LAST_WS = 'mycelium.lastWorkspace'
// Per-user last workspace map ({ [userId]: workspaceId }), preserved across
// explicit logout so a returning user lands where they left off without ever
// leaking their workspace id to another account signing in on the same browser.
const LAST_WS_BY_USER = 'mycelium.lastWorkspaceByUser'
// Sudo-style admin elevation: an admin account runs as a normal user
// and only acts as admin while this is on (cleared on logout). It is
// purely a client signal; the server re-checks the capability and the
// X-Admin-Mode header on every admin call (costa_associati model).
const ADMIN_MODE = 'mycelium.adminMode'
// Sudo-style WORKSPACE role: you operate at the least privilege
// (member) by default and explicitly switch UP to owner/admin when you
// need to mutate clients/workflows/billing. Client signal only; the
// server clamps X-Workspace-Role to the real membership role (a forged
// higher value cannot escalate). Cleared on logout.
const WS_ROLE = 'mycelium.workspaceRole'
type Listener = () => void
const listeners = new Set<Listener>()

function read(): Session | null {
  const raw = localStorage.getItem(KEY)
  if (!raw) return null
  try {
    const v = JSON.parse(raw) as Partial<Session>
    if (!v.token || !v.workspaceId) return null
    return {
      token: v.token,
      workspaceId: v.workspaceId,
      refreshToken: typeof v.refreshToken === 'string' ? v.refreshToken : undefined,
    }
  } catch {
    return null
  }
}

let cache: Session | null = read()
let adminCache: boolean = localStorage.getItem(ADMIN_MODE) === '1'
// '' = default (member). Otherwise one of owner|admin|member|guest.
let wsRoleCache: string = localStorage.getItem(WS_ROLE) ?? ''

export function getSession(): Session | null {
  return cache
}

export function isAdminMode(): boolean {
  return adminCache
}

export function setAdminMode(on: boolean): void {
  adminCache = on
  if (on) localStorage.setItem(ADMIN_MODE, '1')
  else localStorage.removeItem(ADMIN_MODE)
  emit()
}

// '' means "default" (the server treats absent/blank as member).
export function getWorkspaceRole(): string {
  return wsRoleCache
}

export function setWorkspaceRole(role: string): void {
  wsRoleCache = role
  if (role) localStorage.setItem(WS_ROLE, role)
  else localStorage.removeItem(WS_ROLE)
  emit()
}

function readLastWsMap(): Record<string, string> {
  try {
    const raw = localStorage.getItem(LAST_WS_BY_USER)
    if (!raw) return {}
    const parsed = JSON.parse(raw) as unknown
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) return {}
    const out: Record<string, string> = {}
    for (const [k, v] of Object.entries(parsed)) {
      if (typeof v === 'string' && v) out[k] = v
    }
    return out
  } catch {
    return {}
  }
}

function saveLastWsForUser(userId: string | null, workspaceId: string): void {
  if (!userId) return
  try {
    const map = readLastWsMap()
    map[userId] = workspaceId
    localStorage.setItem(LAST_WS_BY_USER, JSON.stringify(map))
  } catch {
    /* ignore storage quota / privacy mode errors */
  }
}

export function lastWorkspaceId(userId?: string | null): string | null {
  const uid = userId !== undefined ? userId : currentUserId()
  if (uid) {
    const remembered = readLastWsMap()[uid]
    if (remembered) return remembered
    return null
  }
  return localStorage.getItem(LAST_WS)
}

function emit(): void {
  for (const l of listeners) l()
}

export function setSession(s: Session): void {
  cache = s
  localStorage.setItem(KEY, JSON.stringify(s))
  localStorage.setItem(LAST_WS, s.workspaceId)
  saveLastWsForUser(userIdOf(s.token), s.workspaceId)
  emit()
}

/** Switch the active workspace. THE entry point — call this, never
 * `setActiveWorkspace`, from UI.
 *
 * Beyond writing the new id it drops the "acting as" elevation. That
 * signal is per-BROWSER, not per-workspace: carried into a tenant where
 * you are a plain member it made the mode chip claim Owner until the
 * membership resolved. It never escalated anything (the server clamps
 * `X-Workspace-Role` to the real membership) — it just lied, and
 * least privilege is the right default in a workspace you just
 * arrived in anyway. */
export function switchWorkspace(workspaceId: string): void {
  if (!cache) return
  if (wsRoleCache) {
    wsRoleCache = ''
    localStorage.removeItem(WS_ROLE)
  }
  setActiveWorkspace(workspaceId)
}

export function setActiveWorkspace(workspaceId: string): void {
  if (!cache) return
  if (cache.workspaceId === workspaceId) return
  // The whole session is written below, tokens included: this tab's may be
  // ones another tab has spent since.
  cache = { ...(takeStoredTokens() ?? cache), workspaceId }
  localStorage.setItem(KEY, JSON.stringify(cache))
  localStorage.setItem(LAST_WS, workspaceId)
  saveLastWsForUser(userIdOf(cache.token), workspaceId)
  emit()
}

/** This tab's session, with the newest tokens the tabs of the browser share:
 * whichever tab renewed them last wrote them to the storage, and this one may
 * still hold those it was opened with. The session of another account, opened
 * in another tab since, is not this tab's: it keeps its own tokens, and two
 * tabs left on the first account share nothing any more. */
export function takeStoredTokens(): Session | null {
  const stored = read()
  if (
    cache &&
    stored &&
    stored.token !== cache.token &&
    userIdOf(stored.token) === userIdOf(cache.token)
  ) {
    cache = { ...cache, token: stored.token, refreshToken: stored.refreshToken }
    emit()
  }
  return cache
}

/** Rotate the access (+ refresh) token of the current session in
 * place. Used by the /auth/refresh interceptor: keeps workspaceId
 * intact and emits so listeners (header bearer cache, etc.) pick
 * up the new credentials immediately. No-op if no session. */
export function updateSessionTokens(
  token: string,
  refreshToken: string | undefined,
): void {
  if (!cache) return
  cache = { ...cache, token, refreshToken }
  localStorage.setItem(KEY, JSON.stringify(cache))
  emit()
}

export function clearSession(): void {
  cache = null
  adminCache = false
  wsRoleCache = ''
  localStorage.removeItem(KEY)
  localStorage.removeItem(ADMIN_MODE)
  localStorage.removeItem(WS_ROLE)
  // Remove the untagged legacy pointer so another account on this browser
  // never inherits it; LAST_WS_BY_USER stays keyed by JWT sub so the same
  // account returns to its own last workspace on the next login.
  localStorage.removeItem(LAST_WS)
  emit()
}

// The JWT 'sub' (user id). Read-only client decode (no verification:
// the server enforces it); used where an endpoint needs the user id
// and there is no /auth/me.
export function currentUserId(): string | null {
  return cache && userIdOf(cache.token)
}

export function userIdOf(token: string): string | null {
  try {
    const part = token.split('.')[1]
    const json = atob(part.replace(/-/g, '+').replace(/_/g, '/'))
    const claims = JSON.parse(json) as { sub?: unknown }
    return typeof claims.sub === 'string' ? claims.sub : null
  } catch {
    return null
  }
}

export function subscribe(l: Listener): () => void {
  listeners.add(l)
  return () => {
    listeners.delete(l)
  }
}
