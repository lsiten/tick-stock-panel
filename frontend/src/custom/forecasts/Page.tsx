import { useEffect, useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Activity, RefreshCw, Settings2 } from 'lucide-react'
import { Link } from 'react-router-dom'
import { PageHeader } from '@/components/PageHeader'
import { EmptyState } from '@/components/EmptyState'
import { api } from '@/lib/api'
import type { ForecastActual, ForecastDashboard, ForecastPrediction } from '@/lib/forecastTypes'
import { QK } from '@/lib/queryKeys'
import { ForecastSetup } from './ForecastSetup'
import {
  beijingTime, Direction, errorMessage, field, modelLabel, primaryButton, Probability,
  secondaryButton, StockName, surface,
} from './shared'

function ActualSummary({ actual, prediction }: { actual?: ForecastActual; prediction: ForecastPrediction }) {
  if (!actual) return <span className="text-secondary">待日线对账</span>
  const sign = actual.return_pct > 0 ? '+' : ''
  return (
    <span className="flex flex-wrap items-center gap-x-2 gap-y-1">
      <Direction value={actual.direction} />
      <span className="font-mono">{sign}{actual.return_pct.toFixed(2)}%</span>
      <span className="text-secondary">{actual.direction === prediction.direction ? '方向命中' : '方向未命中'}</span>
    </span>
  )
}

function ForecastContent({ dashboard, moreHistory, loadingHistory, historyError }: {
  dashboard: ForecastDashboard; moreHistory?: () => void; loadingHistory: boolean; historyError?: string
}) {
  const client = useQueryClient()
  const [editing, setEditing] = useState(false)
  const [symbolFilter, setSymbolFilter] = useState('')
  const [statusFilter, setStatusFilter] = useState('')
  const [visibleRows, setVisibleRows] = useState(12)
  const forecast = useMutation({
    mutationFn: api.runForecasts,
    onSettled: () => client.invalidateQueries({ queryKey: QK.forecasts }),
  })
  const reconcile = useMutation({
    mutationFn: api.reconcileForecasts,
    onSuccess: () => client.invalidateQueries({ queryKey: QK.forecasts }),
  })
  const latest = dashboard.records[0]
  const previewResult = forecast.data?.preview
  const preview = previewResult && (!latest || latest.forecast.date < previewResult.date) ? previewResult : undefined
  const forecastFeedback = previewResult && !preview ? undefined : forecast.data
  const displayedForecast = preview ?? latest?.forecast
  const selected = dashboard.settings
  const latestStocks = Object.entries(displayedForecast?.stocks ?? {})
  const historySymbols = [...new Set(dashboard.records.flatMap(item => Object.keys(item.forecast.stocks)))].sort()
  const history = dashboard.records.flatMap(item =>
    Object.entries(item.forecast.stocks).flatMap(([symbol, prediction]) => {
      const actual = item.actuals[symbol]
      if (symbolFilter && symbolFilter !== symbol) return []
      if (statusFilter && (statusFilter === 'settled') !== Boolean(actual)) return []
      return [{ date: item.forecast.date, symbol, prediction, actual }]
    }),
  )

  return (
    <main className="mx-auto w-full max-w-6xl space-y-6 px-4 py-5 sm:px-6">
      <div className={`${surface} flex flex-wrap items-center justify-between gap-3 p-4`}>
        <div className="min-w-0 space-y-1">
          <p className="text-sm font-semibold">
            {selected.enabled ? '自动运行已开启' : '自动运行已关闭'} <span className="font-normal text-secondary">· {selected.symbols.length} 只标的</span>
          </p>
          <p className="text-xs text-secondary">
            {selected.enabled && dashboard.scheduled.forecast
              ? `下次盘前检查 ${beijingTime(dashboard.scheduled.forecast)} · 下次对账 ${beijingTime(dashboard.scheduled.settle)}（北京时间）`
              : selected.enabled ? '系统调度当前不可用' : '交易日 08:45 预测 · 19:10 对账（北京时间）'}
          </p>
          {selected.notify_feishu && (
            <p className="text-xs text-secondary">{dashboard.feishu === 'ready'
              ? '飞书盘前通知已就绪'
              : '飞书通知已选择，请在预测设置中完成接收配置'}</p>
          )}
          {dashboard.last_run.forecast && !forecastFeedback && <p className="text-xs text-secondary">{beijingTime(dashboard.last_run.forecast.at)} · {dashboard.last_run.forecast.message}</p>}
          {dashboard.calendar_years && <p className="text-xs text-secondary">
            已核验日历覆盖 {Object.entries(dashboard.calendar_years).map(([venue, years]) =>
              `${({ XSHG: '上交所', XSHE: '深交所', XBSE: '北交所' } as Record<string, string>)[venue] ?? venue} ${years.at(-1) ?? '—'} 年`
            ).join(' · ')}
          </p>}
        </div>
        <div className="flex flex-wrap gap-2">
          {selected.symbols.length > 0 && (
            <button type="button" className={primaryButton}
              onClick={() => { if (!forecast.isPending) forecast.mutate() }} disabled={forecast.isPending || editing}>
              <Activity size={15} aria-hidden="true" />{forecast.isPending ? '预测中…' : '手动预测'}
            </button>
          )}
          <button type="button" className={selected.symbols.length ? secondaryButton : primaryButton}
            onClick={() => setEditing(true)} disabled={editing}>
            <Settings2 size={15} aria-hidden="true" />{selected.symbols.length ? '预测设置' : '选择标的'}
          </button>
        </div>
      </div>
      {editing && <ForecastSetup dashboard={dashboard} close={() => setEditing(false)} />}

      <section aria-labelledby="forecast-latest">
        <div className="mb-3 flex flex-wrap items-baseline justify-between gap-2">
          <h2 id="forecast-latest" className="text-base font-semibold text-foreground">{preview ? '下一交易日预览' : '最新预测'}</h2>
          {displayedForecast && <p className="text-xs text-secondary tabular-nums">
            {displayedForecast.date} · 行情截至 {displayedForecast.data_through}
          </p>}
        </div>
        {forecast.error ? <p role="alert" className="mb-3 text-sm text-danger">{errorMessage(forecast.error)}</p>
          : forecastFeedback && <p role="status" className="mb-3 text-sm text-secondary">{forecastFeedback.message}</p>}
        {!displayedForecast ? (
          <div className={surface}>
            <EmptyState icon={Activity} title="还没有盘前预测" hint={selected.symbols.length ? '点击「手动预测」，可生成盘前记录或预览下一交易日。' : '先选择需要跟踪的股票。'} />
          </div>
        ) : (
          <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-3">
            {latestStocks.map(([symbol, prediction]) => {
              const evidence = displayedForecast.research?.[symbol]
              return (
              <article className={`${surface} min-w-0 space-y-4 p-4`} key={symbol}>
                <div className="flex items-start justify-between gap-3">
                  <StockName symbol={symbol} name={dashboard.names[symbol]} />
                  <span className="whitespace-nowrap rounded-md bg-base px-2 py-1 text-xs font-medium">
                    <Direction value={prediction.direction} />倾向
                  </span>
                </div>
                <Probability prediction={prediction} />
                {displayedForecast.advice?.[symbol] && <div className="space-y-1 text-sm leading-relaxed text-secondary">
                  <p className="font-medium text-foreground">操作建议</p>
                  <p>{displayedForecast.advice[symbol].holding}</p>
                  <p>{displayedForecast.advice[symbol].without_position}</p>
                  {displayedForecast.advice[symbol].reassess && <p>{displayedForecast.advice[symbol].reassess}</p>}
                </div>}
                {evidence && <div className="space-y-1 text-sm text-secondary">
                  {evidence.shadow && <p>{evidence.shadow}</p>}
                  <Link className="underline" to={`/watchlist-actions?replay=${evidence.report_id.replaceAll('-', '')}`}>
                    {evidence.blockers.length ? '查看未达门槛的留出证据' : '查看已通过的留出证据'} · {evidence.through}
                  </Link>
                </div>}
                <div className="flex flex-wrap justify-between gap-2 border-t border-border pt-3 text-xs">
                  <span className="text-secondary">{modelLabel[prediction.model]} · {prediction.sample_size} 个历史样本</span>
                  {preview ? <span className="text-secondary">待正式运行</span>
                    : <ActualSummary actual={latest?.actuals[symbol]} prediction={prediction} />}
                </div>
              </article>
              )
            })}
            {Object.entries(displayedForecast.skipped).map(([symbol, reason]) => (
              <article key={symbol} className={`${surface} space-y-3 p-4`}>
                <StockName symbol={symbol} name={dashboard.names[symbol]} />
                <p className="text-sm text-secondary">{reason}</p>
              </article>
            ))}
          </div>
        )}
        <p className="mt-3 text-xs leading-relaxed text-secondary">按复权收盘涨跌幅划分，±0.5% 内为震荡。概率来自历史样本。</p>
      </section>

      <section aria-labelledby="forecast-history">
        <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
          <h2 id="forecast-history" className="text-base font-semibold text-foreground">历史对账</h2>
          <button type="button" className={secondaryButton} onClick={() => reconcile.mutate()} disabled={reconcile.isPending || !latest}>
            <RefreshCw size={14} aria-hidden="true" />{reconcile.isPending ? '对账中…' : '补对账'}
          </button>
        </div>
        {reconcile.error ? <p role="alert" className="mb-3 text-sm text-danger">{errorMessage(reconcile.error)}</p>
          : (reconcile.data ?? dashboard.last_run.settle) && <p role="status" className="mb-3 text-xs text-secondary">{(reconcile.data ?? dashboard.last_run.settle)?.message}</p>}
        <div className={surface}>
          <div className="flex flex-wrap gap-2 border-b border-border p-3">
            <select aria-label="筛选标的" className={field} value={symbolFilter} onChange={event => { setSymbolFilter(event.target.value); setVisibleRows(12) }}>
              <option value="">全部标的</option>
              {historySymbols.map(symbol => <option key={symbol} value={symbol}>{dashboard.names[symbol] ?? symbol}</option>)}
            </select>
            <select aria-label="筛选对账状态" className={field} value={statusFilter} onChange={event => { setStatusFilter(event.target.value); setVisibleRows(12) }}>
              <option value="">全部状态</option><option value="settled">已对账</option><option value="pending">待对账</option>
            </select>
          </div>
          {history.length ? (
            <div className="overflow-x-auto" tabIndex={0} aria-label="预测与实际行情">
              <table className="w-full min-w-max text-left text-xs">
                <thead className="text-secondary">
                  <tr>{['交易日', '标的', '预测', '实际', '开 / 高 / 低 / 收'].map(label => <th key={label} scope="col" className="px-3 py-2.5 font-medium">{label}</th>)}</tr>
                </thead>
                <tbody>
                  {history.slice(0, visibleRows).map(row => (
                    <tr key={`${row.date}:${row.symbol}`} className="border-t border-border hover:bg-base">
                      <td className="px-3 py-2.5 font-mono">{row.date}</td>
                      <td className="px-3 py-2.5"><StockName symbol={row.symbol} name={dashboard.names[row.symbol]} /></td>
                      <td className="px-3 py-2.5"><Direction value={row.prediction.direction} /></td>
                      <td className="px-3 py-2.5"><ActualSummary actual={row.actual} prediction={row.prediction} /></td>
                      <td className="px-3 py-2.5 font-mono">{row.actual
                        ? [row.actual.open, row.actual.high, row.actual.low, row.actual.close].map(price => price.toFixed(2)).join(' / ')
                        : '—'}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          ) : <p className="p-4 text-sm text-secondary">{latest ? '没有符合筛选条件的记录。' : '首条预测生成后会出现在这里。'}</p>}
          {(history.length > visibleRows || moreHistory) && (
            <div className="border-t border-border p-3">
              {history.length > visibleRows
                ? <button type="button" className={secondaryButton} onClick={() => setVisibleRows(previous => previous + 12)}>显示更多记录</button>
                : <button type="button" className={secondaryButton} disabled={loadingHistory} onClick={moreHistory}>
                  {loadingHistory ? '正在加载历史日期…' : historyError ? '重试加载历史日期' : '加载更多历史日期'}
                </button>}
              {historyError && <p role="alert" className="mt-2 text-sm text-danger">{historyError}</p>}
            </div>
          )}
        </div>
      </section>

      {selected.symbols.length > 0 && (
        <section aria-labelledby="forecast-evaluation">
          <h2 id="forecast-evaluation" className="mb-1 text-base font-semibold text-foreground">模型评估</h2>
          <p className="mb-3 text-xs text-secondary">布里尔分数越低，概率预测误差越小。</p>
          <div className={`${surface} divide-y divide-border`}>
            {Object.entries(dashboard.evaluation).map(([symbol, data]) => (
              <div key={symbol} className="grid gap-3 p-4 sm:grid-cols-[minmax(8rem,1fr)_1.25fr_1.5fr] sm:items-center">
                <StockName symbol={symbol} name={dashboard.names[symbol]} />
                <p className="text-xs leading-5 text-secondary">
                  {data.model ? modelLabel[data.model] : '等待首次预测'} · 已对账 {data.samples} 次 · 命中 {data.hits} 次
                </p>
                <p className="text-xs leading-5 text-secondary">
                  {data.samples >= 20
                    ? Object.entries(data.scores).map(([model, score]) => `${modelLabel[model as keyof typeof modelLabel]} ${score.toFixed(3)}`).join(' · ')
                    : '累计 20 次对账后开始评估是否切换模型'}
                </p>
              </div>
            ))}
          </div>
        </section>
      )}
    </main>
  )
}

export function ForecastPage() {
  const [limit, setLimit] = useState(12)
  const [lastRead, setLastRead] = useState<ForecastDashboard>()
  const query = useQuery({
    queryKey: [...QK.forecasts, limit], queryFn: () => api.forecasts(limit),
    refetchInterval: 60_000, placeholderData: previous => previous,
  })
  useEffect(() => {
    if (query.data && !query.isPlaceholderData) setLastRead(query.data)
  }, [query.data, query.isPlaceholderData])
  const dashboard = query.data ?? lastRead
  const canReadMore = dashboard && (dashboard.history_total ?? 0) > dashboard.records.length
  return (
    <div className="min-h-full">
      <PageHeader className="pl-14 md:pl-5" title="盘前预测" subtitle="A 股日线 · 盘前概率、盘后对账与模型评估" />
      {dashboard ? <ForecastContent dashboard={dashboard} loadingHistory={query.isPlaceholderData}
        historyError={query.isError ? errorMessage(query.error) : undefined}
        moreHistory={canReadMore ? () => {
          if (query.isError) void query.refetch()
          else setLimit(Math.min(60, limit + 12))
        } : undefined} />
        : query.isPending ? <p role="status" className="p-6 text-sm text-secondary">正在读取预测记录…</p>
        : <div className="space-y-3 p-6">
          <p role="alert" className="text-sm text-danger">{errorMessage(query.error)}</p>
          <button type="button" className={secondaryButton} onClick={() => void query.refetch()}>重试</button>
        </div>}
    </div>
  )
}
