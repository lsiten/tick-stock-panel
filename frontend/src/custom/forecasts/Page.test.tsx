// @vitest-environment jsdom
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act } from 'react'
import { createRoot } from 'react-dom/client'
import { expect, it, vi } from 'vitest'
import { api } from '@/lib/api'
import type { ForecastDashboard, ForecastPrediction } from '@/lib/forecastTypes'
import { ForecastPage } from './Page'

it('keeps the loaded forecast while retrying a failed history expansion', async () => {
  const distribution = { up: 0.5, flat: 0.2, down: 0.3 }
  const prediction: ForecastPrediction = {
    direction: 'up', model: 'ma20', sample_size: 40, evaluated_sessions: 0,
    forecasts: { ma20: distribution, ma5: distribution, base_rate: distribution },
  }
  const initial: ForecastDashboard = {
    settings: { enabled: false, notify_feishu: false, symbols: ['600406.SH'] },
    feishu: 'unconfigured', history_total: 13, watchlist: [], names: { '600406.SH': '样本股票' },
    scheduled: {}, last_run: {}, evaluation: {},
    records: Array.from({ length: 12 }, (_, index) => ({
      forecast: {
        date: `2026-11-${30 - index}`, created_at: '2026-11-30T00:00:00Z',
        data_through: '2026-11-18', stocks: { '600406.SH': prediction }, skipped: {},
      },
      actuals: {},
    })),
  }
  const load = vi.spyOn(api, 'forecasts')
    .mockResolvedValueOnce(initial)
    .mockRejectedValueOnce(new Error('历史读取暂不可用'))
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const container = document.createElement('div')
  document.body.append(container)
  const root = createRoot(container)
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
  try {
    await act(async () => root.render(<QueryClientProvider client={client}><ForecastPage /></QueryClientProvider>))
    const flushQueryNotifications = () => act(() => new Promise<void>(done => setTimeout(done, 0)))
    await flushQueryNotifications()
    const findButton = (text: string) => Array.from(container.querySelectorAll('button'))
      .find(button => button.textContent === text)
    expect(findButton('加载更多历史日期')).toBeDefined()
    await act(async () => findButton('加载更多历史日期')?.click())
    await flushQueryNotifications()
    expect(findButton('重试加载历史日期')).toBeDefined()
    expect(load.mock.calls.map(([limit]) => limit)).toEqual([12, 24])
    expect(container.textContent).toContain('历史读取暂不可用')
    expect(container.querySelectorAll('tbody tr')).toHaveLength(12)
  } finally {
    await act(() => root.unmount())
    container.remove()
    client.clear()
    load.mockRestore()
    vi.unstubAllGlobals()
  }
})
