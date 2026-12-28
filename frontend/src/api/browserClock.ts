import { getApiUrl } from '../config/api'

let retry: number | undefined
let retryDelay = 15_000

export function browserTimeHeaders() {
  return { 'X-BotDog-Time-Ms': String(Date.now()) }
}

export function handleClockStatus(status: string | null) {
  window.clearTimeout(retry)
  if (status !== 'busy' && status !== 'unavailable') return
  retry = window.setTimeout(() => { void checkBrowserClock() }, retryDelay)
  retryDelay = Math.min(retryDelay * 2, 120_000)
}

// Both web entry points install the existing Bearer interceptor before bootstrap.
export async function checkBrowserClock() {
  try {
    const response = await fetch(getApiUrl('/api/v1/auth/browser-clock'), {
      method: 'POST',
      headers: browserTimeHeaders(),
      signal: AbortSignal.timeout(8000),
    })
    if (response.ok) {
      handleClockStatus((await response.json()).status)
    } else if (response.status >= 500) {
      handleClockStatus('unavailable')
    }
  } catch {
    // An unavailable time source must not prevent normal login.
    handleClockStatus('unavailable')
  }
}
