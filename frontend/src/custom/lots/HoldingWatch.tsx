import { useEffect, useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Activity, Settings2 } from 'lucide-react'
import { Button, ErrorNotice, LoadingLines } from '@/custom/tivelo/ui'
import { HoldingSnapshot } from './HoldingSnapshot'
import { api } from '@/lib/api'
import type { HoldingStatus } from '@/lib/holdingWatchTypes'
import { QK } from '@/lib/queryKeys'
import { HoldingEditor } from './HoldingEditor'

type Names = Record<string, string>
const receipt = { accepted: '接口已接收', blocked: '渠道变化，已阻止投递', unconfirmed: '未确认接收，请查群消息' }
const feedLabels = {
  live: '监控中', waiting: '等待报价', stale: '报价已过期', partial: '部分报价缺失',
  disabled: '行情关闭', offline: '行情不可用', paused: '行情暂停', closed: '非交易时段',
}
const feedWarnings: Partial<Record<keyof typeof feedLabels, string>> = {
  disabled: '实时行情已关闭，盘中不会推送。请在行情设置中启用。',
  offline: '行情服务未运行或数据源不可用，请检查行情设置。',
  paused: '行情服务暂时暂停，恢复后再核对盘中信号。',
  stale: '已隐藏过期的盘中建议。请等待新报价后再判断。',
  partial: '仅显示已核验的个股信息，组合测算和接回建议暂缓。',
}

function useHoldingSnapshot(status: HoldingStatus | undefined, updatedAt: number) {
  const report = status?.report
  const feed = !status?.realtime ? 'disabled' : status.feed?.state ?? 'waiting'
  const [checkedAt, setCheckedAt] = useState(0)
  const now = Math.max(checkedAt, Date.now())
  const deadlines = !report || report.final || (feed !== 'live' && feed !== 'partial') ? []
    : report.rows.map(row => updatedAt + (row.valid_for_ms ?? status?.feed?.valid_for_ms ?? 0))
  const next = Math.min(...deadlines.filter(end => end > now))
  useEffect(() => {
    if (!Number.isFinite(next)) return
    const timer = window.setTimeout(() => setCheckedAt(next), Math.max(0, next - Date.now()))
    return () => window.clearTimeout(timer)
  }, [next])

  if (!report || !deadlines.length || deadlines.every(end => end > now)) return { feed, report } as const
  if (!Number.isFinite(next)) return { feed: 'stale', report: null } as const
  const rows = report.rows.map((row, i) => {
    if (deadlines[i] <= now) return {
      symbol: row.symbol, shares: row.shares, sold: row.sold, avg_sale: row.avg_sale,
      price: null, at: null, vwap: null, action: 'unavailable' as const,
      suggested: 0, reason: '暂无有效报价，等待更新',
    }
    if (row.action === 'restore') return {
      ...row, action: 'hold' as const, suggested: 0, reason: '组合报价不齐，暂缓接回',
    }
    return row
  })
  return {
    feed: 'partial',
    report: { ...report, rows, value: null, gap: null, drawdown: null, risk_stage: null, market_ok: null },
  } as const
}

export function HoldingWatch({ names }: { names: Names }) {
  const client = useQueryClient()
  const [edit, setEdit] = useState<HoldingStatus | null>(null)
  const status = useQuery({
    queryKey: QK.holdingWatch, queryFn: api.holdingStatus,
    refetchInterval: query => query.state.data?.plan?.enabled ? 30_000 : false,
    retry: false,
  })
  const preview = useMutation({ mutationFn: (s: HoldingStatus) => api.holdingPreview(s.plan!) })
  const apply = async (saved: HoldingStatus) => {
    await client.cancelQueries({ queryKey: QK.holdingWatch })
    preview.reset()
    client.setQueryData(QK.holdingWatch, saved)
    setEdit(null)
  }
  const pause = useMutation({
    mutationFn: (s: HoldingStatus) => api.holdingSave({ ...s.plan!, enabled: false }, s.revision),
    onSuccess: apply,
  })
  const s = status.data
  const snapshot = useHoldingSnapshot(s, status.dataUpdatedAt)
  if (!s) return status.isError
    ? <ErrorNotice error="持仓分析暂不可用，原始批次仍可使用。"><Button onClick={() => status.refetch()}>重试</Button></ErrorNotice>
    : <LoadingLines label="正在读取持仓分析" />
  const plan = s.plan
  const current = preview.variables?.revision === s.revision ? preview.data : null
  const feed = snapshot.feed
  const failed = status.isError || !!s.issue
  const active = plan?.enabled && !failed && (feed === 'live' || feed === 'partial')
  const report = current ?? (snapshot.report?.final || active ? snapshot.report : null)
  const label = !plan ? '未设置' : !plan.enabled ? '已暂停' : failed ? '待检查' : feedLabels[feed]
  const warning = plan?.enabled && !failed && feedWarnings[feed]
  return <section className="min-w-0 space-y-3 rounded-card border border-border bg-surface p-4" aria-label="组合监控">
    <div className="flex flex-wrap items-center justify-between gap-2">
      <div className="flex flex-wrap items-center gap-2">
        <Activity aria-hidden="true" className="h-4 w-4 text-accent" />
        <h2 className="text-sm font-semibold">组合监控</h2>
        <span role="status" className={`text-xs ${active && feed === 'live' ? 'text-blue-700 dark:text-blue-300' : 'text-secondary'}`}>{label}</span>
        {plan?.enabled && <span className="text-xs text-secondary">{plan.wecom ? '应用内与企业微信' : '仅应用内'}</span>}
      </div>
      <div className="flex flex-wrap gap-2">
        {plan?.enabled && <Button variant="quiet" disabled={pause.isPending} onClick={() => pause.mutate(s)}>
          {pause.isPending ? '暂停中…' : '暂停监控'}
        </Button>}
        {plan && (current
          ? <Button onClick={() => preview.reset()}>返回最新分析</Button>
          : <Button disabled={preview.isPending} onClick={() => preview.mutate(s)}>{preview.isPending ? '核对中…' : '预览收盘'}</Button>)}
        <Button variant={plan ? 'secondary' : 'primary'} disabled={pause.isPending || (!s.eligible.length && !plan)} onClick={() => setEdit(s)}>
          <Settings2 size={14} aria-hidden="true" />{plan ? '设置与成交' : '设置组合'}
        </Button>
      </div>
    </div>
    {s.issue && <ErrorNotice error={s.issue} />}
    {pause.isError && <ErrorNotice error={pause.error} />}
    {status.isError && <ErrorNotice error="刷新失败，已隐藏上次盘中建议。"><Button onClick={() => status.refetch()}>重试</Button></ErrorNotice>}
    {warning && <p role="alert" className="text-sm text-amber-800 dark:text-amber-300">{warning}</p>}
    {preview.isError && <ErrorNotice error={preview.error} />}
    {plan && report ? <HoldingSnapshot data={report} plan={plan} names={names} preview={!!current} /> :
      <div className="space-y-2 text-sm leading-relaxed text-secondary">
        {plan && <div className="flex flex-wrap gap-x-5 gap-y-1 font-medium text-foreground">
          {plan.positions.map(p => <span key={p.symbol}>{names[p.symbol] ?? p.symbol} · {p.fills.reduce((n, f) => n + (f.side === 'sell' ? -f.qty : f.qty), p.qty).toLocaleString()} 股</span>)}
        </div>}
        {!warning && !failed && <p>{!s.eligible.length ? '先登记带数量的沪深主板或创业板批次。' : !plan
          ? '按实际成交核算回本差额。盘中提示破位风险，收盘复核减仓，已减仓后再评估接回。'
          : !plan.enabled ? '计划已保存，启用前不会发送动态提醒。'
          : feed === 'closed' ? '当前不判断盘中信号，可预览最近一次收盘。'
          : '等待下一轮有效行情，可先预览最近一次收盘。'}</p>}
      </div>}
    <div className="flex flex-wrap justify-between gap-x-4 gap-y-1 border-t border-border/70 pt-3 text-xs text-secondary">
      <span>{plan && `基准日 ${plan.baseline_date} · 回本后目标 ${plan.target_pct}% · `}仅提醒，不下单。请在成交后登记。</span>
      {s.delivery && <span role="status">企业微信 · {s.delivery.at.slice(5, 16).replace('T', ' ')} {receipt[s.delivery.status]}</span>}
    </div>
    {edit && <HoldingEditor status={edit} names={names} onClose={() => setEdit(null)} onSaved={apply} />}
  </section>
}
