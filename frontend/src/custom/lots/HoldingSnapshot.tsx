import type { HoldingPlan, HoldingReport } from '@/lib/holdingWatchTypes'
import { money } from '@/custom/watchlistActions/shared'

type Names = Record<string, string>

function yuan(n?: number | null) {
  return n == null ? '—' : money(n)
}

export function HoldingSnapshot({ data, plan, names, preview = false }: {
  data: HoldingReport; plan: HoldingPlan; names: Names; preview?: boolean
}) {
  const spent = data.drawdown == null ? null : data.drawdown / plan.risk_budget
  const metrics = [
    ['持仓市值', yuan(data.value)],
    [data.gap != null && data.gap <= 0 ? '已盈利' : '距回本', yuan(data.gap == null ? null : Math.abs(data.gap))],
    ['新增回撤 / 预算', yuan(data.drawdown) + ' / ' + money(plan.risk_budget)],
    ['可用现金估算', yuan(data.cash_left)],
  ]
  return <div className="min-w-0 space-y-3" aria-label={preview ? '收盘预览' : '最新分析'}>
    <div className="flex flex-wrap items-center gap-x-2 gap-y-1 text-xs text-secondary">
      <strong className="font-medium text-foreground">{preview ? '只读预览 · ' : ''}{data.day} {data.final ? '收盘' : '盘中'}</strong>
      <span>{data.source}</span><span>{data.market}</span>
    </div>
    <dl className="grid grid-cols-2 gap-3 rounded-lg bg-elevated/60 p-3 lg:grid-cols-[1fr_1fr_1.55fr_1fr]">
      {metrics.map(([name, value], i) => <div key={name} className="min-w-0">
        <dt className="text-xs text-secondary">{name}（元）</dt>
        <dd className="mt-1 break-words font-mono text-sm font-medium tabular-nums text-foreground">{value}</dd>
        {i === 2 && spent != null && <div className="mt-1.5 h-1 overflow-hidden rounded-full bg-border"
          role="meter" aria-label="已用风险预算" aria-valuemin={0} aria-valuemax={100}
          aria-valuenow={Math.min(100, Math.round(spent * 100))} aria-valuetext={`已用 ${(spent*100).toFixed(1)}%`}>
          <div className={`h-full ${spent >= .8 ? 'bg-danger' : spent >= .5 ? 'bg-warning' : 'bg-accent'}`}
            style={{ width: Math.min(100, spent * 100) + '%' }} />
        </div>}
      </div>)}
    </dl>
    <div className="divide-y divide-border/70">
      {data.rows.map(row => <div key={row.symbol} className="grid gap-2 py-3 md:grid-cols-[10rem_minmax(0,1fr)]">
        <div>
          <div className="flex flex-wrap items-baseline gap-2 text-sm font-semibold">
            {names[row.symbol] ?? row.symbol}<span className="font-mono">{yuan(row.price)}</span>
          </div>
          <div className="mt-1 text-xs text-secondary">{row.shares.toLocaleString()} 股 · 已减未补 {row.sold} 股</div>
          {!data.final && row.at && <div className="text-xs text-secondary">报价 {row.at.slice(11, 19)}</div>}
        </div>
        <div className="min-w-0">
          <div className={`text-sm leading-relaxed ${['warning','reduce','risk','unavailable'].includes(row.action) ? 'font-medium text-amber-800 dark:text-amber-300' : 'text-foreground'}`}>{row.reason}</div>
          {row.support != null && <div className="mt-1 flex flex-wrap gap-x-4 gap-y-1 text-xs leading-relaxed text-secondary">
            <span>{data.final ? '下个交易日' : '今日'}观察位 {yuan(row.next_support ?? row.support)}</span>
            <span>分时均价 {yuan(row.vwap)}</span>
            {row.volume_ratio != null && <span>成交量为前 20 日均量的 {(row.volume_ratio * 100).toFixed(0)}%</span>}
            {row.sold > 0 && <><span>已减均价 {yuan(row.avg_sale)}</span><span>正价差上限 {yuan(row.sale_limit)}</span>
              {plan.positions.find(p => p.symbol === row.symbol)?.style === 'swing'
                ? <><span>回踩观察 {yuan(row.next_watch ?? row.watch_price)}</span>
                  <span>站上 20 日线需收至 {yuan(row.next_ma20 ?? row.ma20_cross)}</span></>
                : <span>站上 10 日线需收至 {yuan(row.next_ma10 ?? row.ma10_cross)}</span>}
            </>}
          </div>}
          {preview && data.annual && <div className="mt-2 text-xs leading-relaxed text-secondary">
            {data.annual[row.symbol] ? (() => {
              const annual = data.annual[row.symbol]
              return <>此前一年 · 有效 {annual.days}/{annual.expected} 天，最大收盘回撤 {(annual.drawdown * 100).toFixed(1)}%。
                跌破前十日低点 {annual.broken} 天，其中 {annual.recovered} 天收回。</>
            })() : '此前一年日线样本不足，暂不显示历史统计。'}
          </div>}
        </div>
      </div>)}
    </div>
    <p className="text-xs leading-relaxed text-secondary">回本和新增回撤按登记成交估算，未计税费和分红。正价差按单边 {(plan.fee_bps / 100).toFixed(2)}% 估算。观察价不代表买点。</p>
  </div>
}
