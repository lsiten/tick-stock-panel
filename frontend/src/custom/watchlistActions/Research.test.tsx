// @vitest-environment jsdom
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act } from 'react'
import { createRoot } from 'react-dom/client'
import { createMemoryRouter, RouterProvider } from 'react-router-dom'
import { expect, it, vi } from 'vitest'
import { api } from '@/lib/api'
import type { ActionConfig, ReplayScenario, WatchlistReplayResult } from '@/lib/watchlistActionTypes'
import { Research } from './Research'

const config: ActionConfig = {
  group_id: 'test', capital: 100_000, max_positions: 2, exposure_pct: 0.5, max_gap_pct: 0.02,
  commission_pct: 0, stamp_tax_pct: 0, slippage_bps: 0,
}

it('keeps the destination route when a replay finishes after leaving its form', async () => {
  const request = { config, start: '2026-11-02', end: '2026-11-06',
    extra_slippage_bps: 10, min_closed_orders: 10, max_extra_drawdown_pct: 2 }
  const arm = { closed_orders: 0, rounds: [], exit_pnl: [], unfilled: {},
    net_pct: 0, drawdown_pct: 0, fills: 0, estimated_sessions: 0 }
  const normal: ReplayScenario = {
    arms: { rules: arm, forecast: arm, benchmark: arm, matched: arm }, filtered: [],
  }
  const result: WatchlistReplayResult = {
    id: 'late', members: [], sessions: 0, missing_market_sessions: 0, missing_symbol_sessions: 0,
    diagnostic_blockers: [], factor_file_available: false, request, fingerprints: {}, normal, stress: null,
  }
  let resolve = (_result: WatchlistReplayResult) => {}
  const pending = new Promise<WatchlistReplayResult>(done => { resolve = done })
  const run = vi.spyOn(api, 'runWatchlistReplay').mockReturnValueOnce(pending)
  const router = createMemoryRouter([
    { path: '/watchlist-actions', element: <Research config={config} /> },
    { path: '/strategy-wiki', element: <p>目的页</p> },
  ], { initialEntries: ['/watchlist-actions?study=old'] })
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const container = document.createElement('div')
  document.body.append(container)
  const root = createRoot(container)
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
  const NativeRequest = Request
  // Node fetch rejects AbortSignal instances from the jsdom realm.
  vi.stubGlobal('Request', class extends NativeRequest {
    constructor(input: RequestInfo | URL, init?: RequestInit) {
      super(input, { ...init, signal: undefined })
    }
  })
  try {
    await act(() => root.render(<QueryClientProvider client={client}>
      <RouterProvider router={router} />
    </QueryClientProvider>))
    const form = container.querySelector('form')
    if (!form) throw new Error('Missing replay form')
    const start = form.querySelector<HTMLInputElement>('[name="start"]')
    const end = form.querySelector<HTMLInputElement>('[name="end"]')
    if (!start || !end) throw new Error('Missing date inputs')
    start.value = request.start
    end.value = request.end
    await act(() => { form.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true })) })
    expect(run.mock.calls[0]?.[0]).toEqual(request)
    await act(() => router.navigate('/strategy-wiki?view=research'))
    await act(async () => { resolve(result); await pending })
    expect(router.state.location.pathname + router.state.location.search).toBe('/strategy-wiki?view=research')
  } finally {
    await act(() => root.unmount())
    container.remove()
    run.mockRestore()
    router.dispose()
    client.clear()
    vi.unstubAllGlobals()
  }
})
