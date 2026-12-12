import { lazy, Suspense, useDeferredValue, useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Plus, Search, X } from 'lucide-react'
import { api } from '@/lib/api'
import type { ForecastDashboard, ForecastSettings } from '@/lib/forecastTypes'
import { QK } from '@/lib/queryKeys'
import { errorMessage, field, primaryButton, secondaryButton, surface } from './shared'

const FeishuSettings = lazy(() => import('@/pages/settings/Channels').then(module => ({
  default: module.SettingsChannelsPanel,
})))
const feishuStatus = {
  ready: '已连接，可向已确认的会话发送。',
  awaiting_chat: '智能体已绑定。请先在飞书私聊里给它发一条消息，确认接收会话。',
  ambiguous: '发现多个飞书会话，无法唯一确认发送目标。',
  unconfigured: '还未连接飞书智能体，完成飞书授权或填写应用凭据后即可启用通知。',
} as const

export function ForecastSetup({ dashboard, close }: { dashboard: ForecastDashboard; close: () => void }) {
  const client = useQueryClient()
  const [draft, setDraft] = useState<ForecastSettings>(dashboard.settings)
  const [names, setNames] = useState(dashboard.names)
  const [search, setSearch] = useState('')
  const [showFeishu, setShowFeishu] = useState(false)
  const keyword = useDeferredValue(search.trim())
  const matches = useQuery({
    queryKey: QK.instrumentSearch(keyword, 'stock'),
    queryFn: () => api.instrumentSearch(keyword, 20, 'stock'),
    enabled: keyword.length > 0,
  })
  const watchSymbols = new Set(dashboard.watchlist.map(entry => entry.symbol))
  const watchChoices = dashboard.watchlist.filter(item => !draft.symbols.includes(item.symbol)).slice(0, 12)
  const available = matches.data?.results ?? []
  const save = useMutation({
    mutationFn: api.saveForecastSettings,
    onSuccess: async () => {
      await client.invalidateQueries({ queryKey: QK.forecasts })
      close()
    },
  })
  const canAdd = draft.symbols.length < 50

  function add(symbol: string, name: string) {
    if (!canAdd || draft.symbols.includes(symbol)) return
    setNames(previous => ({ ...previous, [symbol]: name }))
    setDraft(previous => ({ ...previous, symbols: [...previous.symbols, symbol] }))
    setSearch('')
  }

  return (
    <section className={`${surface} p-4 sm:p-5`} aria-labelledby="forecast-setup-title">
      <h2 id="forecast-setup-title" className="text-base font-semibold text-foreground">预测设置</h2>
      <form className="mt-4 space-y-4" onSubmit={event => {
        event.preventDefault()
        if (!save.isPending) save.mutate(draft)
      }}>
        <fieldset className="space-y-3" disabled={save.isPending}>
          <label className="flex items-center gap-2 text-sm">
            <input type="checkbox" className="size-4 accent-accent" checked={draft.enabled}
              onChange={event => setDraft({ ...draft, enabled: event.target.checked })} /> 自动运行
          </label>
          <label className="flex items-center gap-2 text-sm">
            <input type="checkbox" className="size-4 accent-accent" checked={draft.notify_feishu}
              onChange={event => setDraft({ ...draft, notify_feishu: event.target.checked })} /> 盘前通过已绑定的飞书智能体通知
          </label>
          <div className="flex flex-wrap items-center gap-x-3 gap-y-2">
            <p className="text-xs text-secondary" role="status">{feishuStatus[dashboard.feishu]}</p>
            <button type="button" className={secondaryButton} aria-expanded={showFeishu}
              aria-controls="forecast-feishu-config" onClick={() => setShowFeishu(previous => !previous)}>
              {showFeishu ? '收起飞书配置' : dashboard.feishu === 'unconfigured' ? '配置飞书智能体' : '管理飞书智能体'}
            </button>
          </div>
          <label className="block space-y-1.5">
            <span className="text-sm font-medium">查找 A 股股票</span>
            <span className="relative block">
              <Search className="pointer-events-none absolute left-3 top-2.5 size-4 text-muted" aria-hidden="true" />
              <input value={search} onChange={event => setSearch(event.target.value)}
                placeholder="输入名称或代码" className={`${field} w-full pl-9`} />
            </span>
          </label>
          {!keyword && watchChoices.length > 0 && (
            <div className="space-y-2">
              <p className="text-xs text-secondary">从自选添加</p>
              <div className="flex flex-wrap gap-2">
                {watchChoices.map(item => (
                  <button type="button" key={item.symbol} className={secondaryButton}
                    disabled={!canAdd} onClick={() => add(item.symbol, item.name)}>
                    <Plus size={13} aria-hidden="true" /> {item.name}
                  </button>
                ))}
              </div>
            </div>
          )}
          {keyword && (
            <div className="max-h-52 overflow-y-auto rounded-lg border border-border" aria-live="polite">
              {matches.isFetching ? <p className="p-3 text-sm text-secondary">搜索中…</p>
                : matches.isError ? <p className="p-3 text-sm text-danger">搜索失败，请重试。</p>
                : available.length ? available.map(item => {
                  const selected = draft.symbols.includes(item.symbol)
                  return (
                    <button key={item.symbol} type="button" disabled={selected || !canAdd}
                      onClick={() => add(item.symbol, item.name)}
                      className="flex min-h-10 w-full items-center gap-2 border-b border-border px-3 text-left text-sm last:border-0 hover:bg-base focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-accent disabled:opacity-60">
                      <span>{item.name}</span><span className="font-mono text-xs text-secondary">{item.symbol}</span>
                      {watchSymbols.has(item.symbol) && <span className="text-xs text-muted">自选</span>}
                      {selected ? <span className="ml-auto text-xs text-muted">已添加</span>
                        : <Plus className="ml-auto size-4" aria-label="添加" />}
                    </button>
                  )
                }) : <p className="p-3 text-sm text-secondary">没有匹配的 A 股股票。</p>}
            </div>
          )}
          <div>
            <p className="text-sm font-medium">已选标的 <span className="font-mono text-xs text-muted">{draft.symbols.length}/50</span></p>
            {draft.symbols.length === 0 ? <p className="mt-2 text-xs text-secondary">还没有选择标的。</p>
              : <ul className="mt-2 flex flex-wrap gap-2">
                {draft.symbols.map(symbol => (
                  <li key={symbol}>
                    <button type="button" onClick={() => setDraft(previous => ({
                      ...previous, symbols: previous.symbols.filter(item => item !== symbol),
                    }))} className={secondaryButton} aria-label={`移除 ${names[symbol] ?? symbol}`}>
                      {names[symbol] ?? symbol} <X size={13} aria-hidden="true" />
                    </button>
                  </li>
                ))}
              </ul>}
          </div>
        </fieldset>
        {save.error && <p role="alert" className="text-sm text-danger">{errorMessage(save.error)}</p>}
        {draft.enabled && draft.symbols.length === 0 && <p className="text-xs text-secondary">开启自动运行需要至少一只股票。</p>}
        <div className="flex gap-2">
          <button type="submit" className={primaryButton} disabled={save.isPending || (draft.enabled && draft.symbols.length === 0)}>
            {save.isPending ? '保存中…' : '保存设置'}
          </button>
          <button type="button" className={secondaryButton} onClick={close} disabled={save.isPending}>取消</button>
        </div>
      </form>
      {showFeishu && <div id="forecast-feishu-config" className="mt-5 border-t border-border pt-5">
        <Suspense fallback={<p role="status" className="text-sm text-secondary">正在读取飞书配置…</p>}>
          <FeishuSettings embeddedFeishu />
        </Suspense>
      </div>}
    </section>
  )
}
