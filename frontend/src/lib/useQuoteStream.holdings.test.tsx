// @vitest-environment jsdom
import { act } from 'react'
import { createRoot } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { expect, it, vi } from 'vitest'
import { QK } from './queryKeys'
import { useQuoteStream } from './useQuoteStream'

vi.mock('./useDataVersions', () => ({ useDataVersions: () => {} }))
vi.mock('@/components/AlertToast', () => ({ pushAlertToasts: vi.fn() }))

class Source extends EventTarget {
  static current: Source
  constructor() {
    super()
    Source.current = this
  }
  close() {}
  onopen?: () => void
}

function Stream() {
  useQuoteStream(false, undefined)
  return null
}

it('refreshes holding state once per holding batch, and catches up on reconnect', async () => {
  vi.stubGlobal('EventSource', Source)
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
  const client = new QueryClient()
  const root = createRoot(document.createElement('div'))
  const invalidate = vi.spyOn(client, 'invalidateQueries')
  const updates = () => invalidate.mock.calls.filter(([config]) => config?.queryKey === QK.holdingWatch)
  const send = (...sources: string[]) => Source.current.dispatchEvent(new MessageEvent('strategy_alert', {
    data: JSON.stringify({ alerts: sources.map(source => ({ source, type: 'warning' })) }),
  }))
  try {
    await act(async () => root.render(<QueryClientProvider client={client}><Stream /></QueryClientProvider>))
    send('strategy')
    expect(updates()).toHaveLength(0)
    send('holding', 'strategy', 'holding')
    expect(updates()).toHaveLength(1)
    Source.current.onopen?.()
    expect(updates()).toHaveLength(2)
    const visibility = vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('hidden')
    send('holding')
    expect(updates().at(-1)?.[0]?.refetchType).toBe('none')
    visibility.mockReturnValue('visible')
    document.dispatchEvent(new Event('visibilitychange'))
    expect(updates()).toHaveLength(4)
  } finally {
    await act(async () => root.unmount())
    client.clear()
    vi.restoreAllMocks()
    vi.unstubAllGlobals()
  }
})
