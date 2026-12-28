import { afterEach, describe, expect, it, vi } from 'vitest'
import { checkBrowserClock, handleClockStatus } from './browserClock'

afterEach(() => {
  handleClockStatus('done')
  vi.useRealTimers()
  vi.unstubAllGlobals()
})

describe('browser clock', () => {
  it('takes a fresh sample when the sensors become idle and stops on completion', async () => {
    vi.useFakeTimers()
    const fetchMock = vi.fn()
      .mockResolvedValueOnce(Response.json({ status: 'busy' }))
      .mockResolvedValueOnce(Response.json({ status: 'adjusted' }))
    vi.stubGlobal('fetch', fetchMock)
    const start = Date.now()
    await checkBrowserClock()
    expect(fetchMock.mock.calls[0][0]).toContain('/api/v1/auth/browser-clock')
    expect(fetchMock.mock.calls[0][1].method).toBe('POST')
    expect(fetchMock.mock.calls[0][1].headers['X-BotDog-Time-Ms']).toBe(String(start))
    await vi.advanceTimersByTimeAsync(180000)
    expect(fetchMock).toHaveBeenCalledTimes(2)
    expect(Number(fetchMock.mock.calls[1][1].headers['X-BotDog-Time-Ms'])).toBeGreaterThan(start)
  })

  it('does not retry an expired session', async () => {
    vi.useFakeTimers()
    const request = vi.fn().mockResolvedValue(new Response('', { status: 401 }))
    vi.stubGlobal('fetch', request)
    await checkBrowserClock()
    await vi.advanceTimersByTimeAsync(180000)
    expect(request).toHaveBeenCalledTimes(1)
  })
})
