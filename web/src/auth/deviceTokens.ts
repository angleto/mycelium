// The device tokens this browser received when a session opened on it
// (docs/adr/0127), one per address. Sent back with the next login to that
// address, so the server counts this browser's failed attempts apart from
// the address's: an attacker filling the address's count does not slow
// this browser down. It survives logout on purpose: it says this browser
// signed in before, which logging out does not undo, and it grants nothing
// without the password.

const KEY = 'mycelium.deviceTokens'

function load(): Record<string, string> {
  try {
    const raw: unknown = JSON.parse(localStorage.getItem(KEY) ?? '{}')
    if (raw === null || typeof raw !== 'object') return {}
    return Object.fromEntries(
      Object.entries(raw).filter((e): e is [string, string] => typeof e[1] === 'string'),
    )
  } catch {
    return {}
  }
}

function key(email: string): string {
  return email.trim().toLowerCase()
}

export function deviceTokenFor(email: string): string | undefined {
  return load()[key(email)]
}

export function rememberDeviceToken(email: string, token: string | null | undefined): void {
  if (!token) return
  localStorage.setItem(KEY, JSON.stringify({ ...load(), [key(email)]: token }))
}
