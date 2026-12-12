import { Link } from 'react-router-dom'
import { openStockPreview } from '@/extensions/stockPreview'
import type { ActionArm, ActionDashboard, ActionOutcome, ActionPlan, StockAction } from '@/lib/watchlistActionTypes'
import { arms, money, panel, pct } from './shared'

const actions: Record<StockAction, { text: string; color: string }> = {
  exit: { text: '退出', color: 'text-danger' },
  reduce: { text: '减仓', color: 'text-danger' },
  hold: { text: '持有', color: 'text-foreground' },
  buy: { text: '条件买入', color: 'text-accent' },
  watch: { text: '观察', color: 'text-secondary' },
  wait: { text: '等待', color: 'text-secondary' },
}

const outcomeLabels: Record<ActionOutcome['status'], string> = {
  pending: '待结算', filled: '已成交', cancelled: '已撤销', expired: '未成交',
  missing: '委托记录缺失', rejected: '提交未成功',
}

export function Decisions({ plan, names, outcomes, arm, preview = false }: {
  plan: ActionPlan | null; names: Record<string, string>; outcomes: Record<string, ActionOutcome>;
  arm: ActionArm; preview?: boolean
}) {
  if (!plan) return null
  const rows = plan.decisions[arm]
  return <section className={panel} aria-labelledby="decisions-title">
    <h2 id="decisions-title" className="mb-1 text-base font-semibold text-foreground">{preview ? '只读预览 · 日线规则' : '操作清单'}</h2>
    <p className="mb-4 text-sm text-secondary">{plan.group_name} · 行情截至 {plan.signal_date} · {plan.execution_date} 开盘执行</p>
    {rows.length === 0 && <p className="text-sm text-secondary">当前没有符合这个账户范围的标的。</p>}
    <ul className="divide-y divide-border">
      {rows.map(row => {
        const outcome = outcomes[`${arm}:${row.symbol}`]
        const label = actions[row.action]
        return <li key={row.symbol} className="grid gap-2 py-3 text-sm sm:grid-cols-[minmax(9rem,1fr)_minmax(0,2fr)_minmax(8rem,1fr)] sm:items-start">
          <div>
            <button type="button" className="min-h-8 max-w-full break-words text-left font-medium text-foreground hover:underline focus-visible:ring-2 focus-visible:ring-accent"
              onClick={() => openStockPreview({ symbol: row.symbol, name: names[row.symbol] ?? null })}>
              {names[row.symbol] ?? row.symbol}
            </button>
            <div className="num text-xs text-secondary">{row.symbol}{row.held > 0 && ` · 持有 ${row.held} 股`}</div>
          </div>
          <div className="space-y-1">
            <p><span className={`mr-2 font-medium ${label.color}`}>{label.text}</span>{row.reason}</p>
            <div className="num flex flex-wrap gap-x-3 gap-y-1 text-xs text-secondary">
              {row.raw_close != null && <span>昨收参考 ¥{money(row.raw_close)}</span>}
              {row.momentum != null && <span>相对均线 {pct(row.momentum * 100)}</span>}
              {row.forecast_up != null && <span>上涨概率 {money(row.forecast_up * 100)}%</span>}
            </div>
          </div>
          <div className="space-y-1 text-sm">
            {row.qty > 0 && <p className="num">{row.qty} 股{row.expected_weight != null && ` · 约 ${money(row.expected_weight * 100)}% 仓位`}</p>}
            {row.max_buy_price != null && <p className="num text-xs text-secondary">最高成交价 ¥{money(row.max_buy_price)}</p>}
            {outcome && <p className="text-xs text-secondary">
              {outcomeLabels[outcome.status]}{outcome.reason && ` · ${outcome.reason}`}
              {outcome.fill_price != null && ` · ¥${money(outcome.fill_price)}`}
              {outcome.fees != null && ` · 费用 ¥${money(outcome.fees)}`}
            </p>}
            {!preview && !outcome && row.qty > 0 && <p className="text-xs text-secondary">尚无委托回执</p>}
          </div>
        </li>
      })}
    </ul>
  </section>
}

export function Review({ data }: { data: ActionDashboard }) {
  const { coverage, summary } = data
  const differences = summary ? summary.arms.forecast.net_pct - summary.arms.rules.net_pct : null
  const hasStrategyFills = summary && (summary.arms.rules.fills > 0 || summary.arms.forecast.fills > 0)
  return <section className={panel} aria-labelledby="review-title">
    <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
      <h2 id="review-title" className="text-base font-semibold text-foreground">周度复盘</h2>
      <Link className="text-sm text-accent underline" to="/paper">查看模拟盘成交明细</Link>
    </div>
    <p className="mb-3 text-sm text-secondary">比较三组都有定版净值的交易日。策略盈亏包含已成交费用，未成交按到期、撤销或拒单统计。</p>
    {data.expected_sessions && data.expected_sessions.missing > 0 && <p className="mb-3 text-sm text-secondary">
      按交易日历应观察 {data.expected_sessions.count} 日，其中 {data.expected_sessions.missing} 日缺少共同定版净值，可能包含暂停或漏跑日期；净值和回撤仅按已有记录展示。
    </p>}
    {coverage && data.expected_sessions === null && <p className="mb-3 text-sm text-secondary">交易日历覆盖不足，暂无法核对完整观察区间。</p>}
    {coverage && (coverage.incomplete_sessions > 0 || coverage.estimated_sessions > 0 || coverage.unverified_sessions > 0) && (
      <ul className="mb-3 space-y-1 rounded-lg border border-border p-3 text-sm text-secondary" aria-label="结算数据说明">
        {coverage.incomplete_sessions > 0 && <li>{coverage.incomplete_sessions} 个已记录交易日的结算不齐，未纳入三组对照。</li>}
        {coverage.estimated_sessions > 0 && <li>{coverage.estimated_sessions} 个共同交易日含按持仓成本估算的净值，收益和回撤可能偏离实际表现。</li>}
        {coverage.unverified_sessions > 0 && <li>{coverage.unverified_sessions} 个共同交易日的历史净值缺少估值标记。</li>}
      </ul>
    )}
    {data.summary && <div className="mb-4 space-y-2 rounded-lg border border-border p-3">
      <p className="text-sm font-medium">累计表现 <span className="ml-2 text-xs text-secondary">{data.summary.from_date} 至 {data.summary.through} · {data.summary.sessions} 个交易日</span></p>
      <ul className="grid gap-3 sm:grid-cols-3">
        {arms.map(([arm, label]) => {
          const row = data.summary?.arms[arm]
          if (!row) return null
          return <li key={arm} className="min-w-0 text-sm">
            <span>{label}</span>
            <p className="num mt-1 text-lg font-semibold">{pct(row.net_pct)}</p>
            <p className="num text-xs text-secondary">净盈亏 ¥{money(row.net_pnl)} · 回撤 {row.max_drawdown_pct.toFixed(2)}%</p>
            <p className="num mt-1 text-xs text-secondary">
              平均收盘仓位 {row.avg_exposure_pct == null ? '—' : `${row.avg_exposure_pct.toFixed(1)}%`} · 成交 {row.fills} 笔
            </p>
          </li>
        })}
      </ul>
      {hasStrategyFills && differences != null
        ? <p className="text-xs text-secondary">预测组相对日线规则累计收益差 <span className="num">{differences.toFixed(2)} 个百分点</span>，可结合两组仓位和成交数阅读。</p>
        : <p className="text-xs text-secondary">两组策略尚无共同结算日内的成交，预测过滤的交易效果待观察。</p>}
    </div>}
    {data.issues.length > 0 ? <p className="text-sm text-secondary">模拟账户有异常，收益对照暂不可用。</p>
    : data.weeks.length === 0 ? <p className="text-sm text-secondary">等待首个执行日盘后结算。</p>
      : <div className="overflow-x-auto" tabIndex={0} role="region" aria-label="三组周度收益对照">
        <table className="w-full min-w-max text-left text-sm">
          <thead className="text-xs text-secondary">
            <tr>{['周起始', '对照组', '净收益', '净盈亏', '超额', '最大回撤', '平均收盘仓位', '成交 / 委托', '未成交', '费用', '期末净值'].map(name =>
              <th key={name} scope="col" className="px-2 py-2 font-medium">{name}</th>)}</tr>
          </thead>
          <tbody>{data.weeks.flatMap(week => arms.map(([arm, label]) => {
            const row = week.arms[arm]
            const base = week.arms.benchmark.net_pct
            const excess = row.net_pct != null && base != null && arm !== 'benchmark' ? row.net_pct - base : null
            return <tr key={`${week.week}:${arm}`} className="border-t border-border">
              <td className="num px-2 py-2" title={`结算至 ${week.through} · ${week.sessions} 个共同交易日`}>{week.week}</td>
              <th className="px-2 py-2 font-medium" scope="row">{label}</th>
              <td className="num px-2 py-2">{pct(row.net_pct)}</td>
              <td className="num px-2 py-2">¥{money(row.net_pnl)}</td>
              <td className="num px-2 py-2">{excess == null ? '—' : `${excess.toFixed(2)} 个百分点`}</td>
              <td className="num px-2 py-2">{row.max_drawdown_pct == null ? '—' : `${row.max_drawdown_pct.toFixed(2)}%`}</td>
              <td className="num px-2 py-2">{row.avg_exposure_pct == null ? '—' : `${row.avg_exposure_pct.toFixed(1)}%`}</td>
              <td className="num px-2 py-2">{row.fills} / {row.requested}</td>
              <td className="num px-2 py-2">{row.unfilled}</td>
              <td className="num px-2 py-2">¥{money(row.fees)}</td>
              <td className="num px-2 py-2">¥{money(row.nav)}</td>
            </tr>
          }))}</tbody>
        </table>
      </div>}
  </section>
}
