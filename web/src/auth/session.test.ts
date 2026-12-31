import { beforeEach, describe, expect, it } from 'vitest'
import { clearSession, lastWorkspaceId, setActiveWorkspace, setSession } from './session'

function jwtFor(sub: string): string {
  const payload = btoa(JSON.stringify({ sub })).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '')
  return `h.${payload}.s`
}

describe('per-user last workspace persistence', () => {
  beforeEach(() => {
    localStorage.clear()
    clearSession()
  })

  it('restores the same user’s last workspace across logout and login', () => {
    const userA = 'user-a'
    setSession({ token: jwtFor(userA), workspaceId: 'ws-a1' })
    setActiveWorkspace('ws-a2')
    clearSession()

    expect(lastWorkspaceId(userA)).toBe('ws-a2')
  })

  it('does not leak one user’s workspace to another account on the same browser', () => {
    const userA = 'user-a'
    const userB = 'user-b'
    setSession({ token: jwtFor(userA), workspaceId: 'ws-a1' })
    clearSession()

    expect(lastWorkspaceId(userB)).toBeNull()
    expect(lastWorkspaceId(null)).toBeNull()

    setSession({ token: jwtFor(userB), workspaceId: 'ws-b1' })
    clearSession()

    expect(lastWorkspaceId(userA)).toBe('ws-a1')
    expect(lastWorkspaceId(userB)).toBe('ws-b1')
  })
})
