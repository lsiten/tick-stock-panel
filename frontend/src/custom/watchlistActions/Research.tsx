import { useEffect, useLayoutEffect, useRef, useState } from 'react'
import type { FormEvent } from 'react'
import { useMutation, useQuery } from '@tanstack/react-query'
import { useLocation, useSearchParams } from 'react-router-dom'
import { api } from '@/lib/api'
import { downloadBlob } from '@/lib/resourceTransfer'
import type {
  ActionArm, ActionConfig, ProbabilityGate, ReplayArm, ReplayScenario, TradeAttributionResult,
} from '@/lib/watchlistActionTypes'
import { arms, button, field, message, money, panel, pct, primaryButton } from './shared'
import { Holdouts } from './Holdouts'
import { recordMetric } from './usage'

const labels: Record<ReplayArm | 'probability' | 'entry_return' | 'entry_execution', string> = {
  rules: '日线规则', forecast: '日线规则 + 固定 MA20 预测', probability: '日线规则 + 盘前概率',
  benchmark: '等权持有', matched: '等权持有 · 同风险预算',
  entry_return: '日线规则 + 相邻开盘收益', entry_execution: '日线规则 + 实际平仓收益',
}
const comparison = ['rules', 'forecast', 'probability', 'entry_execution', 'entry_return', 'matched', 'benchmark'] as const
const gateLabels: Record<ProbabilityGate, string> = {
  missing_forecast: '缺少预测', small_sample: '条件样本不足', not_up: '模型未判涨',
  below_margin: '上涨优势未达门槛', allowed: '概率门槛放行',
}
const gateOrder: ProbabilityGate[] = ['missing_forecast', 'small_sample', 'not_up', 'below_margin', 'allowed']
const singleStockDefaults: ActionConfig = {
  group_id: 'single-symbol-research', capital: 100_000, max_positions: 1, exposure_pct: 0.6,
  max_gap_pct: 0.02, commission_pct: 0.00025, stamp_tax_pct: 0.0005, slippage_bps: 5,
}

export function TradeDetails({ data }: { data: TradeAttributionResult }) {
  return <div className="space-y-3 text-sm">
    <div className="flex flex-wrap gap-3">
      {data.unfilled && Object.entries(data.unfilled).map(([reason, count]) =>
        <span key={reason} className="text-secondary">{reason} · {count} 笔</span>)}
    </div>
    {data.exit_pnl.length > 0 && <ul className="space-y-1">
      {data.exit_pnl.map(row => <li key={row.reason}>{row.reason} · ¥{money(row.pnl)}</li>)}
    </ul>}
    {data.rounds.length === 0
      ? <p className="text-secondary">暂无已平仓回合。</p>
      : <div className="overflow-x-auto">
        <table className="w-full min-w-max text-left">
          <thead><tr>{['标的', '开仓日', '平仓日', '股数', '入场原因', '退出原因', '扣费盈亏'].map(label =>
            <th className="px-2 py-1" key={label} scope="col">{label}</th>)}</tr></thead>
          <tbody>{data.rounds.slice(-30).reverse().map((row, index) =>
            <tr className="border-t border-border" key={`${row.symbol}-${row.close_date}-${index}`}>
              {[row.symbol, row.open_date, row.close_date, row.qty, row.entry_reason, row.exit_reason, money(row.pnl)]
                .map((value, column) => <td className="px-2 py-1" key={column}>{value}</td>)}
            </tr>)}</tbody>
        </table>
        {data.rounds.length > 30 && <p className="p-2 text-xs text-secondary">显示最近 30 个回合。</p>}
      </div>}
  </div>
}

export function Attribution({ arm, study, through }: { arm: ActionArm; study: string; through?: string }) {
  const [open, setOpen] = useState(false)
  const result = useQuery({
    queryKey: ['watchlist-attribution', study, arm],
    queryFn: () => api.watchlistAttribution(arm, study),
    enabled: open,
    refetchOnMount: 'always',
  })
  useEffect(() => {
    if (!open || !through || !result.data || (!result.data.rounds.length && !Object.keys(result.data.unfilled).length)) return
    const day = new Date(`${through}T00:00:00Z`)
    day.setUTCDate(day.getUTCDate() - (day.getUTCDay() + 6) % 7)
    recordMetric({ kind: 'review', week: day.toISOString().slice(0, 10) })
  }, [open, through, result.data])
  return <details className={panel} onToggle={event => setOpen(event.currentTarget.open)}>
    <summary className="cursor-pointer font-medium text-foreground">累计逐笔归因 · {arms.find(([key]) => key === arm)?.[1]}</summary>
    <div className="mt-3">
      {result.isFetching && <p role="status" className="text-sm text-secondary">读取成交与回执…</p>}
      {result.isError && <p role="alert" className="text-sm text-danger">{message(result.error)} <button type="button" className={button} onClick={() => void result.refetch()}>重试</button></p>}
      {result.data && <TradeDetails data={result.data} />}
    </div>
  </details>
}

function Scenario({ result, stress }: { result: ReplayScenario; stress: boolean }) {
  return <section className="space-y-2" aria-label={stress ? '压力情景' : '基准费用'}>
    <h3 className="font-medium text-foreground">{stress ? '提高滑点后的压力结果' : '预设费用下的对照'}</h3>
    <p className="text-xs text-secondary sm:hidden">横向滑动可查看全部指标。</p>
    <div className="overflow-x-auto focus-visible:ring-2 focus-visible:ring-accent" tabIndex={0} aria-label="回放指标表，可横向滚动">
      <table className="w-full min-w-max text-left text-sm">
        <thead><tr>{['对照组', '净收益', '最大回撤', '成交', '已平仓', '成交率', '成交额 / 平均净值', '估值异常日'].map(label =>
          <th className="px-2 py-1" key={label} scope="col">{label}</th>)}</tr></thead>
        <tbody>{comparison.map(arm => {
          const row = result.arms[arm]
          return row && <tr className="border-t border-border" key={arm}>
            <th className="px-2 py-1 font-normal" scope="row">{labels[arm]}</th>
            <td className="num px-2 py-1">{pct(row.net_pct)}</td>
            <td className="num px-2 py-1">{row.drawdown_pct.toFixed(2)}%</td>
            <td className="num px-2 py-1">{row.fills}</td>
            <td className="num px-2 py-1">{row.closed_entries ?? row.closed_orders}</td>
            <td className="num px-2 py-1">{row.fill_rate == null ? '—' : `${(row.fill_rate * 100).toFixed(1)}%`}</td>
            <td className="num px-2 py-1">{row.turnover_pct == null ? '—' : `${row.turnover_pct.toFixed(2)}%`}</td>
            <td className="num px-2 py-1">{row.estimated_sessions}</td>
          </tr>
        })}</tbody>
      </table>
    </div>
  </section>
}

export function Research({ config }: { config: ActionConfig | null }) {
  const [search, setSearch] = useSearchParams()
  const location = useLocation()
  const route = useRef(location.key)
  useLayoutEffect(() => { route.current = location.key }, [location.key])
  const key = search.get('replay') ?? ''
  const saved = useQuery({
    queryKey: ['watchlist-replay', key], queryFn: () => api.savedWatchlistReplay(key), enabled: !!key,
  })
  const run = useMutation({ mutationFn: api.runWatchlistReplay })
  const rerun = useMutation({
    mutationFn: api.rerunWatchlistReplay,
    onSuccess: () => { void saved.refetch() },
  })
  const result = saved.data ?? (run.data?.id === key ? run.data : undefined)
  const busy = run.isPending || rerun.isPending
  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (busy) return
    const form = new FormData(event.currentTarget)
    const symbol = String(form.get('symbol')).trim().toUpperCase()
    if (!config && !symbol) return
    const launchedFrom = route.current
    run.mutate({
      config: symbol ? { ...(config ?? singleStockDefaults), max_positions: 1 } : config ?? singleStockDefaults,
      start: String(form.get('start')), end: String(form.get('end')),
      extra_slippage_bps: Number(form.get('stress')), min_closed_orders: Number(form.get('samples')),
      max_extra_drawdown_pct: Number(form.get('drawdown')),
      ...(symbol ? { single_symbol: symbol, probability_margin: Number(form.get('margin')) / 100 } : {}),
    }, {
      onSuccess: completed => {
        if (route.current !== launchedFrom) return
        setSearch(previous => {
          const next = new URLSearchParams(previous)
          next.set('replay', completed.id)
          next.delete('holdout')
          return next
        }, { replace: true })
      },
    })
  }

  return <details className={panel} open={key ? true : undefined}>
    <summary className="cursor-pointer font-medium text-foreground">自选策略对照回放</summary>
    <div className="mt-3 space-y-4">
      <p className="text-sm text-secondary">按指定标的或当前分组回看历史行情。回放使用独立账本，可按冻结快照重跑。</p>
      <form className="flex flex-wrap items-end gap-3" onSubmit={submit}>
        <label className="grid gap-1 text-xs text-secondary">首个执行日<input className={field} name="start" type="date" required /></label>
        <label className="grid gap-1 text-xs text-secondary">最后执行日<input className={field} name="end" type="date" required /></label>
        <label className="grid gap-1 text-xs text-secondary">压力额外滑点（基点）<input className={field} name="stress" type="number" min={0} max={50} step={0.1} defaultValue={10} required /></label>
        <label className="grid gap-1 text-xs text-secondary">每对照组最少平仓委托<input className={field} name="samples" type="number" min={1} max={1000} defaultValue={10} required /></label>
        <label className="grid gap-1 text-xs text-secondary">允许额外回撤（百分点）<input className={field} name="drawdown" type="number" min={0} max={20} step={0.1} defaultValue={2} required /></label>
        <label className="grid gap-1 text-xs text-secondary">单股 A/B/C 标的{config ? '（可选）' : ''}<input className={field} name="symbol" placeholder="600000.SH" pattern="[0-9]{6}\.[A-Za-z]{2}" required={!config} /></label>
        <label className="grid gap-1 text-xs text-secondary">上涨最小概率优势（百分点）<input className={field} name="margin" type="number" min={0} max={100} step={0.1} defaultValue={5} required /></label>
        <button type="submit" disabled={busy} className={primaryButton}>{run.isPending ? '回放中…' : '运行对照回放'}</button>
      </form>
      {(run.error || saved.error || rerun.error) && <p role="alert" className="text-sm text-danger">{message(run.error ?? saved.error ?? rerun.error)}</p>}
      {key && saved.isPending && !result && <p role="status" className="text-sm text-secondary">读取已保存回放…</p>}
      {result && <>
        <div className="flex flex-wrap items-center gap-2">
          <p className="text-sm text-secondary">{result.members.length} 只股票 · {result.sessions} 个交易日 · 缺少日线 {result.missing_symbol_sessions} 个标的日</p>
          <button type="button" className={primaryButton} disabled={busy} onClick={() => rerun.mutate(result.id)}>{rerun.isPending ? '重跑中…' : '按冻结快照重跑'}</button>
          <button type="button" className={button} onClick={() => downloadBlob(
            new Blob([JSON.stringify(result, null, 2)], { type: 'application/json' }), `tsp-replay-${result.id}.json`,
          )}>导出研究结果</button>
        </div>
        {!result.factor_file_available && <p className="text-sm text-secondary">缺少公司行为因子文件，成交与盈亏仅供诊断。</p>}
        {result.market_coverage && <details className="space-y-2 text-sm text-secondary">
          <summary className="cursor-pointer text-foreground">行情覆盖 · {result.market_coverage.confirmed_no_trade.length} 日已确认无成交</summary>
          <ul className="space-y-1">
            <li>信号收盘缺口 · {result.market_coverage.signal_gaps.join('、') || '无'}</li>
            <li>执行日行情缺口 · {result.market_coverage.price_gaps.join('、') || '无'}</li>
            <li>已确认无成交 · {result.market_coverage.confirmed_no_trade.join('、') || '无'}</li>
          </ul>
        </details>}
        {result.probability_evaluation && <section className="space-y-2">
          <h3 className="font-medium text-foreground">{result.mode === 'sealed_holdout' ? '盘前概率组 · 冻结留出验证' : '盘前概率组 · 单股开发样本'}</h3>
          <p className="text-sm text-secondary">
            已结算预测 {result.probability_evaluation.settled} / {result.probability_evaluation.eligible_sessions ?? result.probability_evaluation.sessions} 个可评分交易日
            {' · '}Brier {result.probability_evaluation.brier?.toFixed(3) ?? '—'}
            {' · '}历史频率基线 {result.probability_evaluation.base_rate_brier?.toFixed(3) ?? '—'}
            {result.probability_evaluation.entry_gate_days != null &&
              ` · 概率门槛放行 ${result.probability_evaluation.entry_gate_days} 日`}
          </p>
          {result.forecast_diagnostics && <details className="space-y-2 text-sm text-secondary">
            <summary className="cursor-pointer text-foreground">查看概率组入场诊断</summary>
            {result.mode === 'single_symbol_development' && <p>回放前已结算 {result.forecast_diagnostics.warmup_settled} 次历史预测。</p>}
            <ul className="space-y-1">
              {gateOrder.map(gate => <li key={gate}>
                {gateLabels[gate]} · {result.forecast_diagnostics?.gate_days[gate] ?? 0} 日
                {' · '}原规则买入时 {result.normal.rules_entry_gates?.[gate] ?? 0} 笔
              </li>)}
            </ul>
          </details>}
          {result.candidate_blockers?.length ? <ul className="space-y-1 text-sm text-secondary">
            {result.candidate_blockers.map(reason => <li key={reason}>{reason}</li>)}
          </ul> : <p className="text-sm text-secondary">候选组达到预设门槛。</p>}
          {result.forecast_input_checks && <details className="space-y-2 text-sm text-secondary">
            <summary className="cursor-pointer text-foreground">查看归档预测输入核验</summary>
            <ul className="space-y-1">
              {([
                ['verified', '已核验'], ['missing_legacy', '旧归档缺少可核验输入'], ['mismatch', '归档与快照不符'],
              ] as const).map(([status, label]) => {
                const days = Object.entries(result.forecast_input_checks ?? {})
                  .filter(([, check]) => check.status === status).map(([day]) => day)
                return <li key={status}>{label} · {days.length} 日{days.length > 0 && `（${days.join('、')}）`}</li>
              })}
            </ul>
          </details>}
        </section>}
        {!!result.walk_forward?.length && <details className="space-y-2">
          <summary className="cursor-pointer text-sm">开发期步进验证</summary>
          <ul className="space-y-1 text-sm text-secondary">
            {result.walk_forward.map(fold => <li key={fold.test_start}>
              {fold.test_start} 至 {fold.test_end} · {fold.selected && fold.test
                ? `训练期选定 ${(fold.selected.margin * 100).toFixed(1)} 个百分点，测试净收益增量 ${pct(fold.test.probability.net_pct - fold.test.rules.net_pct)}，候选平仓 ${fold.test.probability.closed_orders} 笔`
                : '训练期平仓样本不足，未选参数'}
            </li>)}
          </ul>
        </details>}
        {result.entry_execution_research && <details className="space-y-2 text-sm text-secondary">
          <summary className="cursor-pointer text-foreground">实际平仓收益研究组</summary>
          <p>用原规则实际模拟成交的完整平仓训练。仅纳入信号收盘时已知的平仓结果，至少 20 笔且平均扣费收益为正才放行买入。</p>
          <p>放行 {result.entry_execution_research.allowed_days} / {result.entry_execution_research.sessions} 日。
            最后一个决策日有 {result.entry_execution_research.last_sample_count} 笔可用样本，平均扣费收益 {result.entry_execution_research.last_mean_pct == null ? '—' : pct(result.entry_execution_research.last_mean_pct)}。
            因行情或公司行为缺口剔除 {result.entry_execution_research.excluded_labels} 笔。</p>
          {!!result.entry_execution_research.blockers?.length && <ul className="space-y-1">
            {result.entry_execution_research.blockers.map(reason => <li key={reason}>{reason}</li>)}
          </ul>}
        </details>}
        {result.entry_return_research && <details className="space-y-2 text-sm text-secondary">
          <summary className="cursor-pointer text-foreground">T+1 相邻开盘收益对照</summary>
          <p>在 {result.entry_return_research.sessions} 日中放行 {result.entry_return_research.allowed_days} 日。
            训练只使用已结束的开盘到下一交易日开盘样本，成交结果沿用原策略的退出规则。新版平仓门槛按完整平仓的入场委托计数。</p>
          {result.entry_return_research.sample_ready_days != null && <p>
            达到训练样本下限 {result.entry_return_research.sample_ready_days} 日，最后一日可用训练样本 {result.entry_return_research.last_sample_count} 笔。
          </p>}
          {!!result.entry_return_research.blockers?.length && <ul className="space-y-1">
            {result.entry_return_research.blockers.map(reason => <li key={reason}>{reason}</li>)}
          </ul>}
        </details>}
        {result.mode === 'single_symbol_development' && <Holdouts development={result.id} />}
        {result.probability_evaluation ? <details className="space-y-2">
          <summary className="cursor-pointer text-sm">固定 MA20 预测组的诊断结果</summary>
          {result.diagnostic_blockers.length > 0
            ? <ul className="space-y-1 text-sm text-secondary">{result.diagnostic_blockers.map(reason => <li key={reason}>{reason}</li>)}</ul>
            : <p className="text-sm text-secondary">固定 MA20 预测组达到预设诊断门槛。</p>}
        </details> : result.diagnostic_blockers.length > 0
          ? <ul className="space-y-1 text-sm text-secondary" aria-label="诊断待验证项">{result.diagnostic_blockers.map(reason => <li key={reason}>{reason}</li>)}</ul>
          : <p className="text-sm text-secondary">本次回放达到预设诊断门槛，仍需用逐日冻结的自选池和前向模拟确认。</p>}
        <Scenario result={result.normal} stress={false} />
        {result.stress && <Scenario result={result.stress} stress />}
        <details className="space-y-2"><summary className="cursor-pointer text-sm">预测过滤挡掉的原规则委托</summary>
          <p className="text-xs text-secondary">已实现盈亏来自原规则实际平仓，可能仅覆盖部分持仓。</p>
          {result.normal.filtered.length === 0 && <p className="text-sm text-secondary">该区间没有对应委托。</p>}
          <ul className="space-y-1 text-sm">
            {result.normal.filtered.slice(-30).map(row => <li key={`${row.execution_date}:${row.symbol}`}>
              {row.execution_date} · {row.symbol} · {row.reason ?? (row.status === 'filled' ? '原规则已成交' : row.status)} · {row.realized_pnl == null ? '暂无平仓盈亏' : `已实现 ¥${money(row.realized_pnl)}`}
            </li>)}
          </ul>
        </details>
        <details className="space-y-2"><summary className="cursor-pointer text-sm">原规则成交归因</summary><TradeDetails data={result.normal.arms.rules} /></details>
      </>}
    </div>
  </details>
}
