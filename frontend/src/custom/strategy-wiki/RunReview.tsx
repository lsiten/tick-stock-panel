import { useState } from 'react'
import { useMutation, useQueryClient } from '@tanstack/react-query'
import { QK } from '@/lib/queryKeys'
import { fmtPct, fmtPrice } from '@/lib/format'
import { wikiApi } from './api'
import type { Conclusion, WikiRun } from './api'
import { Failure, field, label, panel, primary, utcDate } from './shared'

const metrics = [
  { id: 'total_return', name: '累计收益', format: fmtPct, delta: (value: number) => `${(value * 100).toFixed(2)} 个百分点` },
  { id: 'max_drawdown', name: '最大回撤', format: fmtPct, delta: (value: number) => `${(value * 100).toFixed(2)} 个百分点` },
  { id: 'n_trades', name: '交易笔数', format: (value?: number | null) => value == null ? '—' : String(value), delta: String },
  { id: 'sharpe', name: '夏普比率', format: fmtPrice, delta: (value: number) => fmtPrice(value) },
] as const

const verdicts = [
  { id: 'observe', name: '继续观察' },
  { id: 'supported', name: '支持当前假设' },
  { id: 'rejected', name: '不支持当前假设' },
  { id: 'insufficient', name: '证据不足' },
] as const

const checks: Readonly<Record<string, string>> = {
  passed: '通过', failed: '异常', insufficient: '样本不足', partial: '部分通过', error: '出错', cancelled: '取消',
}

export function RunReview({ pairId, run }: { readonly pairId: string; readonly run: WikiRun }) {
  const [conclusion, setConclusion] = useState<Conclusion>('observe')
  const [note, setNote] = useState('')
  const qc = useQueryClient()
  const add = useMutation({
    mutationFn: () => wikiApi.feedback(pairId, run.run_id, { conclusion, note }),
    onSuccess: async () => {
      setNote('')
      await qc.invalidateQueries({ queryKey: [...QK.strategyWiki, 'runs', pairId] })
    },
  })
  const ev = run.evidence
  const hasComparison = run.comparison?.comparable
  return <article className={`${panel} space-y-4`}>
    <div>
      <h3 className="font-semibold">{run.sample === 'development' ? '调试样本' : '留出样本'} · {run.run_id}</h3>
      <p className="mt-1 text-sm text-secondary">{ev.config.start} 至 {ev.config.end} · {ev.config.price_basis} · {utcDate(run.created_at)}</p>
    </div>
    <div className="overflow-x-auto">
      <table className="w-full table-auto text-left text-sm tabular-nums">
        <thead><tr className="border-b border-border text-secondary">
          <th scope="col" className="py-2 pr-3">指标</th><th scope="col" className="py-2 pr-3">本次</th>
          {hasComparison && <th scope="col" className="py-2">较基线</th>}
        </tr></thead>
        <tbody>{metrics.map(item => {
          const delta = run.comparison?.delta[item.id]
          return <tr key={item.id} className="border-b border-border">
            <th scope="row" className="py-2 pr-3 font-normal">{item.name}</th>
            <td className="py-2 pr-3">{item.format(ev.result_summary[item.id])}</td>
            {hasComparison && <td className="py-2">{delta == null ? '—' : item.delta(delta)}</td>}
          </tr>
        })}</tbody>
      </table>
    </div>
    {(ev.result_summary.n_trades == null || ev.result_summary.n_trades === 0) && <p className="text-sm text-secondary">这段样本没有可用的成交统计，暂时无法判断交易表现。</p>}
    {run.comparison && <p className="break-words text-sm text-secondary">
      {hasComparison ? `基线 ${run.baseline_run_id} · 同区间、数据、策略版本及成本` : `基线 ${run.baseline_run_id} · ${run.comparison.reasons.join('、')}`}
    </p>}
    <details className="text-sm">
      <summary className="cursor-pointer font-medium">证据和有效参数</summary>
      <dl className="mt-2 space-y-2 break-all text-secondary">
        <div>行情指纹 {ev.data.sha256}</div><div>策略指纹 {ev.strategy.sha256}</div>
        <div>未来数据抽样检查 {checks[ev.lookahead.status] ?? ev.lookahead.status}</div>
        <div>成交时点检查 {checks[ev.execution_timing.status] ?? ev.execution_timing.status}</div>
        <div>滑点 {ev.config.slippage_bps} bps · 敞口上限 {fmtPct(ev.config.max_exposure_pct)}</div>
      </dl>
      <pre className="mt-2 whitespace-pre-wrap break-all rounded-lg bg-surface p-2 text-xs">{JSON.stringify(ev.config.params ?? {}, null, 2)}</pre>
      <a target="_blank" rel="noreferrer" className="mt-2 inline-block text-accent underline underline-offset-4"
        href={`/api/backtest/strategy/runs/${encodeURIComponent(run.run_id)}/evidence`}>原始回测证据</a>
    </details>
    {!!run.feedback.length && <ul className="space-y-2 border-t border-border pt-3 text-sm">
      {run.feedback.map(item => <li key={item.id} className="min-w-0 break-words">
        <p className="font-medium">{verdicts.find(verdict => verdict.id === item.conclusion)?.name} · {utcDate(item.recorded_at)}</p>
        <p className="whitespace-pre-wrap text-secondary">{item.note}</p>
      </li>)}
    </ul>}
    <form className="space-y-3 border-t border-border pt-3" onSubmit={event => { event.preventDefault(); if (note.trim()) add.mutate() }}>
      <h4 className="font-semibold">记录调试反馈</h4>
      <label className={label}>证据结论
        <select className={field} value={conclusion} onChange={event => {
          const selected = verdicts.find(item => item.id === event.target.value)
          if (selected) setConclusion(selected.id)
        }}>{verdicts.map(item => <option key={item.id} value={item.id}>{item.name}</option>)}</select>
      </label>
      <label className={label}>观察、反例与下一次拟核对的参数
        <textarea className={`${field} py-2`} rows={3} value={note} maxLength={8000} required onChange={event => setNote(event.target.value)} />
      </label>
      <button className={primary} disabled={add.isPending || !note.trim()}>{add.isPending ? '记录中…' : '记录反馈'}</button>
      {add.isError && <Failure error={add.error} />}
      {add.isSuccess && <p role="status" className="text-sm text-secondary">反馈已写入本次回测记录。</p>}
    </form>
  </article>
}
