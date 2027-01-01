// @vitest-environment jsdom
import { act } from 'react'
import { createRoot } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { api } from '@/lib/api'
import type { HoldingPlan, HoldingReport, HoldingStatus } from '@/lib/holdingWatchTypes'
import { HoldingWatch } from './HoldingWatch'

const symbol = '600001.SH'
const position = {
  symbol, qty: 1200, cost_price: 12, buy_date: null, step: 300, style: 'swing' as const, fills: [],
}
const plan: HoldingPlan = {
  baseline_date: '2026-07-30', baseline_value: 7000, cash: 4000, target_pct: 20,
  risk_budget: 700, fee_bps: 20, enabled: true, wecom: true, sector_etfs: [],
  positions: [{ ...position, fills: [{ side: 'sell', day: '2026-07-29', qty: 500, price: 10.5 }] }],
}
const report: HoldingReport = {
  day: '2026-07-31', final: true, source: '测试日线', market: '样本不足', market_ok: null,
  value: 7000, gap: 2150, drawdown: 0, risk_stage: 0, cash_left: 4000,
  rows: [{ symbol, shares: 700, sold: 500, price: 10, at: null, avg_sale: 10.5, vwap: 10.1,
    action: 'hold', reason: '仅观察', suggested: 0, support: 9.6, next_support: 9.5,
    sale_limit: 10.45, watch_price: 10.1, next_watch: 10.09, next_ma20: 10.55 }],
}
const status: HoldingStatus = {
  revision: 'first', plan, eligible: [position], channel: '测试渠道', realtime: true, issue: '',
  report: null, delivery: null,
}
let element: HTMLDivElement
let root: ReturnType<typeof createRoot>
let client: QueryClient
const button = (label: string) => {
  const found = Array.from(document.querySelectorAll('button')).find(b => b.textContent === label)
  if (!found) throw new Error(`未找到按钮 ${label}`)
  return found
}

async function settle() {
  await act(async () => { await new Promise(resolve => { setTimeout(resolve, 12) }) })
}

async function render(data: HoldingStatus) {
  vi.spyOn(api, 'holdingStatus').mockResolvedValue(data)
  await act(() => root.render(<QueryClientProvider client={client}>
    <HoldingWatch names={{ [symbol]: '测试股票' }} />
  </QueryClientProvider>))
  await settle()
}
beforeEach(() => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
  element = document.createElement('div')
  document.body.append(element)
  root = createRoot(element)
  client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } })
})
afterEach(async () => {
  await act(() => root.unmount())
  element.remove()
  client.clear()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

it('keeps real inventory and a read-only preview separate from the live state', async () => {
  const preview = vi.spyOn(api, 'holdingPreview').mockResolvedValue(report)
  const save = vi.spyOn(api, 'holdingSave')
  await render(status)
  expect(element.textContent).toContain('700 股')
  await act(() => button('预览收盘').click())
  await settle()
  expect(preview).toHaveBeenCalledWith(plan)
  expect(element.textContent).toContain('已减未补 500 股')
  expect(element.textContent).toContain('下个交易日观察位 9.50')
  expect(element.textContent).toContain('回踩观察 10.09')
  expect(element.textContent).toContain('正价差上限 10.45')
  expect(element.textContent).toContain('2,150.00')
  expect(save).not.toHaveBeenCalled()
  await act(() => button('返回最新分析').click())
  await settle()
  expect(element.textContent).not.toContain('下个交易日观察位')
})

it('saves only after explicit submit, preserving trade history and the original revision', async () => {
  const save = vi.spyOn(api, 'holdingSave').mockResolvedValue({ ...status, revision: 'changed' })
  await render(status)
  await act(() => button('设置与成交').click())
  expect(document.querySelector('[role=dialog]')).toBeTruthy()
  const field = document.querySelector<HTMLInputElement>('input[name=fee_bps]')!
  field.value = '12.5'
  await act(() => button('登记成交').click())
  expect(save).not.toHaveBeenCalled()
  await act(() => (document.querySelector('[aria-label="移除第 2 笔成交"]') as HTMLButtonElement).click())
  await act(() => button('保存计划').click())
  await settle()
  expect(save).toHaveBeenCalledTimes(1)
  expect(save).toHaveBeenCalledWith({ ...plan, fee_bps: 12.5 }, 'first')
  expect(document.querySelector('[role=dialog]')).toBeNull()
})

it('does not turn missing portfolio quotes into zero, or an unconfirmed receipt into success', async () => {
  await render({ ...status, realtime: false, report: { ...report, value: null, gap: null, drawdown: null },
    delivery: { at: '2026-07-31T15:00:00+08:00', status: 'unconfirmed' } })
  expect(element.textContent).toContain('未确认接收')
  expect(element.textContent).toContain('实时行情已关闭')
  expect([...document.querySelectorAll('dd')].slice(0,2).map(x => x.textContent)).toEqual(['—','—'])
})

it('validates the clip and disables an unconfigured group channel', async () => {
  const save = vi.spyOn(api, 'holdingSave')
  await render({ ...status, channel: '' })
  await act(() => button('设置与成交').click())
  expect(document.querySelector<HTMLInputElement>('input[name=wecom]')!.disabled).toBe(true)
  document.querySelector<HTMLInputElement>('input[name="600001.SH-step"]')!.value = '150'
  await act(() => button('保存计划').click())
  expect(document.querySelector('[role=alert]')?.textContent).toContain('100 股')
  expect(save).not.toHaveBeenCalled()
  await act(() => button('取消').click())
  expect(document.querySelector('[role=dialog]')).toBeNull()
})


it('requires explicit confirmation to remove a recorded sale', async () => {
  const save = vi.spyOn(api, 'holdingSave')
  await render(status)
  await act(() => button('设置与成交').click())
  await act(() => button('移除').click())
  await act(() => button('保存计划').click())
  expect(save).not.toHaveBeenCalled()
  expect(document.querySelector('[role=alert]')?.textContent).toContain('确认移除')
})

it('pauses without replacing the confirmed trade record', async () => {
  const paused = { ...plan, enabled: false }
  const save = vi.spyOn(api, 'holdingSave').mockResolvedValue({ ...status, plan: paused, revision: 'paused' })
  await render(status)
  await act(() => button('暂停监控').click())
  await settle()
  expect(save).toHaveBeenCalledWith(paused, 'first')
  expect(element.textContent).toContain('已暂停')
  expect(element.textContent).toContain('700 股')
})

const live: HoldingReport = {
  ...report, final: false,
  rows: [{ ...report.rows[0], action: 'restore', reason: '可考虑接回 100 股', suggested: 100,
    at: '2026-07-31T10:00:00+08:00' }],
}

it.each([
  ['stale', '报价已过期'],
  ['paused', '行情暂停'],
  ['offline', '行情不可用'],
  ['closed', '非交易时段'],
] as const)('does not present an old intraday recommendation as live while %s', async (state, label) => {
  await render({ ...status, report: live, feed: { state, valid_for_ms: null } })
  expect(element.textContent).toContain(label)
  expect(element.textContent).not.toContain('可考虑接回')
  expect(element.textContent).toContain('700 股')
  expect(button('预览收盘').disabled).toBe(false)
})

it('expires before the next refresh without saving or sending a notification', async () => {
  const save = vi.spyOn(api, 'holdingSave')
  await render({ ...status, report: live, feed: { state: 'live', valid_for_ms: 2000 } })
  expect(element.textContent).toContain('可考虑接回 100 股')
  const cached = client.getQueryData<HoldingStatus>(['holding-watch'])!
  await act(async () => {
    client.setQueryData(['holding-watch'], { ...cached, feed: { state: 'live', valid_for_ms: 1 } })
  })
  await settle()
  expect(element.textContent).toContain('报价已过期')
  expect(element.textContent).not.toContain('可考虑接回')
  expect(save).not.toHaveBeenCalled()
})

it('keeps a verified close visible while the market is closed', async () => {
  await render({ ...status, report, feed: { state: 'closed', valid_for_ms: null } })
  expect(element.textContent).toContain('非交易时段')
  expect(element.textContent).toContain('2026-07-31 收盘')
  expect(element.textContent).toContain('下个交易日观察位')
})

it('expires each quote separately while preserving fresh risk and blocking all buybacks', async () => {
  vi.useFakeTimers()
  const snapshot = {
    ...status, feed: { state: 'live' as const, valid_for_ms: 3000 },
    report: { ...live, rows: [
      { ...live.rows[0], action: 'reduce' as const, reason: '甲风险提示', valid_for_ms: 3000 },
      { ...live.rows[0], symbol: '600002.SH', action: 'reduce' as const, reason: '乙风险提示', valid_for_ms: 15000 },
      { ...live.rows[0], symbol: '600003.SH', valid_for_ms: 12000 },
    ] },
  }
  try {
    const read = vi.spyOn(api, 'holdingStatus').mockResolvedValue(snapshot)
    client.setDefaultOptions({ queries: { staleTime: Infinity, retry: false } })
    client.setQueryData(['holding-watch'], snapshot)
    await act(async () => root.render(<QueryClientProvider client={client}>
      <HoldingWatch names={{}} />
    </QueryClientProvider>))
    expect(element.textContent).toContain('甲风险提示')
    expect(element.textContent).toContain('乙风险提示')
    expect(element.textContent).toContain('可考虑接回')
    await act(async () => { await vi.advanceTimersByTimeAsync(3000) })
    expect(element.textContent).toContain('部分报价缺失')
    expect(element.textContent).not.toContain('甲风险提示')
    expect(element.textContent).toContain('乙风险提示')
    expect(element.textContent).not.toContain('可考虑接回')
    expect(element.querySelector('dd')?.textContent).toBe('—')
    await act(async () => { await vi.advanceTimersByTimeAsync(9000) })
    expect(element.textContent).toContain('乙风险提示')
    await act(async () => { await vi.advanceTimersByTimeAsync(3000) })
    expect(element.textContent).toContain('报价已过期')
    expect(element.textContent).not.toContain('乙风险提示')
    expect(read).not.toHaveBeenCalled()
    expect(snapshot.report.rows[0].reason).toBe('甲风险提示')
    await act(async () => {
      client.setQueryData(['holding-watch'], { ...snapshot, report: live })
      await vi.advanceTimersByTimeAsync(1)
    })
    expect(element.textContent).toContain('可考虑接回')
    expect(element.textContent).toContain('2,150.00')
    await act(async () => { await vi.advanceTimersByTimeAsync(2999) })
    expect(element.textContent).toContain('报价已过期')
  } finally {
    vi.useRealTimers()
  }
})
