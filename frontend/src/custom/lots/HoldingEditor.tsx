import { useEffect, useRef, useState, type FormEvent } from 'react'
import { useMutation } from '@tanstack/react-query'
import { Plus, X } from 'lucide-react'
import { Modal } from '@/components/Modal'
import { DatePicker } from '@/components/DatePicker'
import { Button, ErrorNotice, inputClass } from '@/custom/tivelo/ui'
import { api } from '@/lib/api'
import type { HoldingLeg, HoldingPlan, HoldingStatus } from '@/lib/holdingWatchTypes'
import { HoldingSnapshot } from './HoldingSnapshot'

const amounts = [
  ['baseline_value', '基准持仓市值（元）'],
  ['risk_budget', '可再回撤（元）'],
  ['cash', '基准日可用现金（元）'],
  ['fee_bps', '单边费用（基点）'],
  ['target_pct', '回本后盈利目标（%）'],
] as const

function newDraft(status: HoldingStatus) {
  const stored = status.plan
  return status.eligible.map(base => {
    const saved = stored?.positions.find(p => p.symbol === base.symbol)
    const changed = !!saved && (saved.qty !== base.qty || saved.buy_date !== base.buy_date || saved.cost_price !== base.cost_price)
    const leg = changed ? base : saved ?? base
    return { ...leg, changed, selected: stored ? !!saved : false,
      fills: leg.fills.map((f, i) => ({ ...f, key: String(i) })) }
  })
}

function number(data: FormData, key: string) {
  const raw = String(data.get(key) ?? '').trim()
  if (!raw || !/^\d+(?:\.\d+)?$/.test(raw) || !Number.isFinite(Number(raw))) {
    throw new Error('请填入完整的非负数字，金额使用元，数量使用股。')
  }
  return Number(raw)
}

export function HoldingEditor({ status, names, onClose, onSaved }: {
  status: HoldingStatus; names: Record<string, string>; onClose: () => void; onSaved: (s: HoldingStatus) => void
}) {
  const plan = status.plan
  const today = new Intl.DateTimeFormat('sv-SE', { timeZone: 'Asia/Shanghai' }).format(new Date())
  const [day, setDay] = useState(plan?.baseline_date ?? '')
  const [rows, setRows] = useState(() => newDraft(status))
  const key = useRef(0)
  const [error, setError] = useState('')
  const preview = useMutation({ mutationFn: api.holdingPreview })
  const result = useRef<HTMLDivElement>(null)
  useEffect(() => {
    if (preview.data) result.current?.scrollIntoView?.({ block: 'nearest' })
  }, [preview.data])
  const save = useMutation({ mutationFn: (p: HoldingPlan) => api.holdingSave(p, status.revision), onSuccess: onSaved })
  const busy = preview.isPending || save.isPending
  const missing = plan?.positions.filter(p => !rows.some(r => r.symbol === p.symbol)) ?? []
  const removedTrades = plan?.positions.some(p => {
    const row = rows.find(r => r.symbol === p.symbol)
    return p.fills.length > 0 && (!row?.selected || row.changed || p.fills.some((_, i) => !row.fills.some(f => f.key === String(i))))
  })
  const reset = () => {
    setError('')
    preview.reset()
    save.reset()
  }
  function update(index: number, patch: Partial<(typeof rows)[number]>) {
    reset()
    setRows(prev => prev.map((row, i) => i === index ? { ...row, ...patch } : row))
  }
  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (busy) return
    reset()
    const data = new FormData(event.currentTarget)
    try {
      if (!day || day > today) throw new Error('请选择风险基准日期。')
      const positions: HoldingLeg[] = rows.filter(r => r.selected).map(row => {
        const { symbol, qty, cost_price, buy_date } = row
        const step = number(data, symbol + '-step')
        if (!step || step % 100) throw new Error('单次股数应为 100 股的正整数倍。')
        const fills = row.fills.map(f => {
          const id = symbol + '-' + f.key
          if (!f.day || f.day > today) throw new Error('请核对每笔实际成交日期。')
          return { day: f.day, qty: number(data, id + '-qty'), price: number(data, id + '-price'),
            side: data.get(id + '-side') as 'sell' | 'buy' }
        })
        return { symbol, qty, cost_price, buy_date, fills, step, style: data.get(symbol + '-style') as HoldingLeg['style'] }
      })
      if (!positions.length) throw new Error('请至少选择一只持仓。')
      if (positions.length > 30) throw new Error('一个组合最多选择 30 只股票。')
      const value: HoldingPlan = {
        baseline_date: day, positions, enabled: data.has('enabled'), wecom: data.has('wecom'),
        baseline_value: number(data, 'baseline_value'), risk_budget: number(data, 'risk_budget'),
        cash: number(data, 'cash'), fee_bps: number(data, 'fee_bps'), target_pct: number(data, 'target_pct'),
        sector_etfs: String(data.get('etfs')).trim().toUpperCase().split(/[,，\s]+/).filter(Boolean),
      }
      if (!value.risk_budget || !value.baseline_value || value.risk_budget > value.baseline_value) {
        throw new Error('可再回撤须大于零，且不能超过基准市值。')
      }
      if ((event.nativeEvent as SubmitEvent).submitter?.getAttribute('value') === 'save') {
        if (removedTrades && !data.has('accept-removal')) throw new Error('保存前，请确认移除已登记的成交。')
        save.mutate(value)
      } else preview.mutate(value)
    } catch (e) {
      setError(e instanceof Error ? e.message : '请检查输入。')
    }
  }
  return <Modal ariaLabel="组合设置与成交" onClose={() => { if (!busy) onClose() }} closeOnBackdrop={false}
    panelClassName="w-[96vw] max-w-3xl rounded-card border border-border bg-surface shadow-xl">
    <form onSubmit={submit} onChange={reset} className="flex max-h-[90dvh] min-h-0 flex-col text-sm">
      <header className="flex items-center justify-between gap-3 border-b border-border px-4 py-3">
        <h2 className="font-semibold">组合设置与成交</h2>
        <Button aria-label="关闭" variant="quiet" onClick={onClose} disabled={busy}><X size={16} aria-hidden="true" /></Button>
      </header>
      <div className="min-h-0 space-y-4 overflow-y-auto p-4">
        <fieldset className="space-y-4" disabled={busy}>
          <legend className="font-medium">先回本，再跟踪盈利目标</legend>
          <div className="grid grid-cols-2 gap-3 sm:grid-cols-3">
            <div className="min-w-0 space-y-1 text-xs text-secondary">
              <span>风险基准日</span>
              <DatePicker value={day} onChange={d => { reset(); setDay(d) }} max={today} placeholder="选择基准日" />
            </div>
            {amounts.map(([name, label]) => <label className="grid min-w-0 gap-1 text-xs text-secondary" key={name}>
              {label}<input className={inputClass} name={name} inputMode="decimal" required
                defaultValue={plan?.[name] ?? ({ fee_bps: 20, target_pct: 20, cash: 0 } as Record<string, number>)[name]} />
            </label>)}
          </div>
          <p className="text-xs leading-relaxed text-secondary">填入基准日已成交后的剩余市值和现金。之后的成交会自动调整现金和风险。20 个基点相当于 0.2%。</p>
          <label className="grid gap-1 text-xs text-secondary">板块 ETF（可选，最多 4 只）
            <input className={inputClass} name="etfs" defaultValue={plan?.sector_etfs.join(', ') ?? ''}
              placeholder="填写本机 ETF 代码，多个用逗号分隔" />
          </label>
          <section className="space-y-2">
            <h3 className="font-medium">选择原始批次，登记已确认成交</h3>
            <p className="text-xs leading-relaxed text-secondary">同一股票的批次合并计算。按成交顺序录入减仓和接回，不要同时修改原始批次数量。没有成交就留空。</p>
            {!!missing.length && <p role="alert" className="text-warning">原批次已移除，保存后将退出组合。请先核对 {missing.map(x => x.symbol).join('、')}</p>}
            {rows.map((row, i) => <section key={row.symbol} className="space-y-3 rounded-lg border border-border p-3">
              <label className="flex min-h-8 flex-wrap items-center gap-2 font-medium">
                <input type="checkbox" checked={row.selected} onChange={e => update(i, { selected: e.target.checked })} />
                {names[row.symbol] ?? row.symbol} <span className="text-xs font-normal text-secondary">{row.symbol} · 原始 {row.qty} 股</span>
              </label>
              {row.changed && <p role="alert" className="text-warning">原批次发生变化。为防止重复扣减，旧成交未带入，请重新核对。</p>}
              <div hidden={!row.selected}>
                <fieldset className="space-y-3" disabled={!row.selected || busy}>
                  <div className="grid grid-cols-1 gap-2 sm:grid-cols-[1fr_9rem]">
                    <label className="grid gap-1 text-xs text-secondary">判断方式
                      <select className={inputClass} defaultValue={row.style} name={row.symbol + '-style'}>
                        <option value="close">收盘跌破才减 · 收回 10 日线再看接回</option>
                        <option value="swing">反弹受阻复核 · 回踩止跌或两日站上 20 日线</option>
                      </select>
                    </label>
                    <label className="grid gap-1 text-xs text-secondary">单次上限（股）
                      <input inputMode="numeric" required name={row.symbol + '-step'} defaultValue={row.step} className={inputClass} />
                    </label>
                  </div>
                  {row.fills.map((f, j) => {
                    const id = row.symbol + '-' + f.key
                    return <div key={f.key} className="grid grid-cols-2 items-end gap-2 sm:grid-cols-[1.35fr_1fr_1fr_1fr_auto]">
                      <div className="min-w-0 space-y-1 text-xs text-secondary">
                        <span>成交日期</span>
                        <DatePicker value={f.day} max={today} onChange={d => update(i, { fills: row.fills.map(x => x === f ? { ...x, day: d } : x) })} />
                      </div>
                      <label className="grid gap-1 text-xs text-secondary">方向
                        <select name={id + '-side'} defaultValue={f.side} className={inputClass}><option value="sell">减仓</option><option value="buy">接回</option></select>
                      </label>
                      <label className="grid gap-1 text-xs text-secondary">成交股数
                        <input inputMode="numeric" required name={id + '-qty'} className={inputClass} defaultValue={f.qty || ''} />
                      </label>
                      <label className="grid gap-1 text-xs text-secondary">均价（元）
                        <input inputMode="decimal" required name={id + '-price'} className={inputClass} defaultValue={f.price || ''} />
                      </label>
                      <Button variant="quiet" aria-label={`移除第 ${j + 1} 笔成交`} onClick={() => update(i, { fills: row.fills.filter(x => x !== f) })}>移除</Button>
                    </div>
                  })}
                  <Button onClick={() => update(i, { fills: [...row.fills, { key: 'new' + key.current++, day: '', side: 'sell', qty: 0, price: 0 }] })}>
                    <Plus size={14} aria-hidden="true" />登记成交
                  </Button>
                </fieldset>
              </div>
            </section>)}
          </section>
          {removedTrades && <label className="flex min-h-10 items-center gap-2 text-warning">
            <input type="checkbox" name="accept-removal" />确认移除本次取消选择或删除的已登记成交
          </label>}
          <div className="space-y-1">
            <label className="flex min-h-9 items-center gap-2"><input type="checkbox" name="enabled" defaultChecked={plan?.enabled} />启用持仓监控和应用内提醒</label>
            <label className="flex min-h-9 items-center gap-2"><input type="checkbox" name="wecom" disabled={!status.channel}
              defaultChecked={!!status.channel && plan?.wecom} />同步推送企业微信{status.channel ? ' · ' + status.channel : '（请先在通知设置中配置）'}</label>
            <p className="text-xs text-secondary">只推送行情、预警和建议股数，不发送组合市值、总成本或现金余额。仅提醒，不下单。</p>
          </div>
        </fieldset>
        {preview.data && preview.variables && <div ref={result} aria-live="polite">
          <HoldingSnapshot data={preview.data} names={names} plan={preview.variables} preview />
        </div>}
      </div>
      <footer className="space-y-2 border-t border-border p-3">
        {(error || save.error || preview.error) && <ErrorNotice error={error || save.error || preview.error} />}
        <div className="flex flex-wrap justify-end gap-2">
          <Button disabled={busy} onClick={onClose}>取消</Button>
          <Button type="submit" value="preview" disabled={busy}>{preview.isPending ? '正在核验…' : '只读预览'}</Button>
          <Button type="submit" value="save" variant="primary" disabled={busy}>{save.isPending ? '保存中…' : '保存计划'}</Button>
        </div>
      </footer>
    </form>
  </Modal>
}
