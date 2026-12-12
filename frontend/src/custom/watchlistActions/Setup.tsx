import { useState } from 'react'
import type { FormEvent } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { api } from '@/lib/api'
import { QK } from '@/lib/queryKeys'
import { downloadBlob } from '@/lib/resourceTransfer'
import type { ActionConfig } from '@/lib/watchlistActionTypes'
import { Decisions } from './Results'
import { Research } from './Research'
import { button, field, message, panel, primaryButton } from './shared'
import { recordMetric } from './usage'

const fields = [
  { name: 'capital', label: '每组模拟本金（元）', value: 100000, min: 10000, max: 100000000, step: 1000 },
  { name: 'max_positions', label: '策略最多持仓数', value: 5, min: 1, max: 20, step: 1 },
  { name: 'exposure_pct', label: '策略目标仓位上限（%）', value: 60, min: 5, max: 100, step: 1 },
  { name: 'max_gap_pct', label: '买价高于昨收的上限（%）', value: 2, min: 0, max: 10, step: 0.1 },
] as const

const costs = [
  { name: 'commission_pct', label: '双边佣金（%）', value: 0.025, min: 0, max: 1, step: 0.001 },
  { name: 'stamp_tax_pct', label: '卖出印花税（%）', value: 0.05, min: 0, max: 1, step: 0.001 },
  { name: 'slippage_bps', label: '滑点（基点）', value: 5, min: 0, max: 100, step: 0.1 },
] as const

type InputValues = Partial<Record<(typeof fields[number] | typeof costs[number])['name'], number>>
const percent = new Set(['exposure_pct', 'max_gap_pct', 'commission_pct', 'stamp_tax_pct'])

function NumberFields({ items, defaults }: {
  items: readonly (typeof fields[number] | typeof costs[number])[]
  defaults: InputValues
}) {
  return <div className="grid gap-4 sm:grid-cols-2">
    {items.map(item => <label key={item.name} className="grid gap-1 text-sm text-secondary">
      {item.label}
      <input className={field} type="number" name={item.name} defaultValue={defaults[item.name] ?? item.value} required
        min={item.min} max={item.max} step={item.step} />
    </label>)}
  </div>
}

export function Setup({ preferredGroup }: { preferredGroup: string | null }) {
  const qc = useQueryClient()
  const groups = useQuery({ queryKey: QK.watchlistGroups, queryFn: api.watchlistGroups })
  const [selection, setSelection] = useState<string | null>(null)
  const available = groups.data?.groups ?? []
  const selected = available.find(group => group.id === (selection ?? preferredGroup))?.id ?? ''
  const [enteredAt] = useState(Date.now)
  const [defaults, setDefaults] = useState<InputValues>({})
  const [templateError, setTemplateError] = useState('')
  const [config, setConfig] = useState<ActionConfig | null>(null)
  const preview = useMutation({
    mutationFn: api.previewWatchlistActions,
    onSuccess: result => recordMetric({
      kind: 'preview', elapsedMs: Date.now() - enteredAt, ready: !!result.plan,
      category: result.plan ? '已就绪' : result.missing.length ? '缺行情'
        : result.message?.includes('日历') ? '缺交易日历'
          : result.message?.includes('窗口') || result.message?.includes('等待今日收盘') ? '等待盘后'
            : result.symbols.length === 0 ? '分组无标的' : '数据待检查',
    }),
    onError: () => recordMetric({ kind: 'preview', elapsedMs: Date.now() - enteredAt, ready: false, category: '请求失败' }),
  })
  const prepare = useMutation({
    mutationFn: api.watchlistPrepare,
    onSuccess: () => { if (config) preview.mutate(config) },
  })
  const start = useMutation({
    mutationFn: api.startWatchlistActions,
    onSuccess: async () => {
      await qc.invalidateQueries({ queryKey: QK.watchlistActions })
    },
  })

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const values = new FormData(event.currentTarget)
    const number = (name: string) => Number(values.get(name))
    const config: ActionConfig = {
      group_id: selected,
      capital: number('capital'),
      max_positions: number('max_positions'),
      exposure_pct: number('exposure_pct') / 100,
      max_gap_pct: number('max_gap_pct') / 100,
      commission_pct: number('commission_pct') / 100,
      stamp_tax_pct: number('stamp_tax_pct') / 100,
      slippage_bps: number('slippage_bps'),
    }
    setConfig(config)
    preview.mutate(config)
  }

  async function importTemplate(file: File) {
    setTemplateError('')
    try {
      if (file.size > 16_000) throw new Error('配置文件过大')
      const payload: unknown = JSON.parse(await file.text())
      if (!payload || typeof payload !== 'object' || !('format' in payload) || payload.format !== 'tsp-watchlist-config-v1' ||
          !('settings' in payload) || !payload.settings || typeof payload.settings !== 'object') throw new Error('请选择操作清单参数模板')
      const next: InputValues = {}
      for (const item of [...fields, ...costs]) {
        const value: unknown = Object.getOwnPropertyDescriptor(payload.settings, item.name)?.value
        if (typeof value !== 'number' || !Number.isFinite(value)) throw new Error(`缺少有效参数 ${item.label}`)
        const input = Number((value * (percent.has(item.name) ? 100 : 1)).toFixed(8))
        if (input < item.min || input > item.max || (item.name === 'max_positions' && !Number.isInteger(input))) {
          throw new Error(`参数超出范围 ${item.label}`)
        }
        next[item.name] = input
      }
      setDefaults(next)
      setConfig(null)
      preview.reset()
    } catch (error) {
      setTemplateError(message(error))
    }
  }

  return <>
  <section className={`${panel} max-w-3xl space-y-4`} aria-labelledby="setup-title">
    <h2 id="setup-title" className="text-base font-semibold text-foreground">预览自选股操作清单</h2>
    <p className="text-sm text-secondary">先核对分组和行情，再创建模拟账户。</p>
    {groups.isPending && <p role="status" className="text-sm text-secondary">正在读取自选分组…</p>}
    {groups.isError && <div role="alert" className="flex flex-wrap items-center gap-3 text-sm text-danger">
      {message(groups.error)} <button type="button" className={button} onClick={() => void groups.refetch()}>重试</button>
    </div>}
    {groups.isSuccess && available.length === 0 && <p className="text-sm text-secondary">请先在自选页建一个分组并添加 A 股。</p>}
    {available.length > 0 && <form onSubmit={submit} onChange={() => {
      setConfig(null)
      preview.reset()
      prepare.reset()
      start.reset()
    }} className="space-y-4">
      <fieldset disabled={start.isPending || prepare.isPending || preview.isPending} className="space-y-4">
        <label className="grid gap-1 text-sm text-secondary">自选分组
          <select className={field} required value={selected} onChange={event => setSelection(event.target.value)}>
            <option value="">请选择分组</option>
            {available.map(group => <option key={group.id} value={group.id}>{group.name}</option>)}
          </select>
        </label>
        <NumberFields key={JSON.stringify(defaults)} items={fields} defaults={defaults} />
        <details>
          <summary className="cursor-pointer py-2 text-sm text-secondary">设置三组共用的成交成本</summary>
          <NumberFields key={JSON.stringify(defaults)} items={costs} defaults={defaults} />
        </details>
        <label className="grid gap-1 text-sm text-secondary">导入参数模板
          <input type="file" className="max-w-full text-sm" accept=".json,application/json" onChange={event => {
            const file = event.target.files?.[0]
            if (file) void importTemplate(file)
            event.target.value = ''
          }} />
        </label>
        {templateError && <p role="alert" className="text-sm text-danger">{templateError}</p>}
        <p className="text-xs text-secondary">分组和参数在本轮实验中固定。策略股票池随该分组更新，基准保留首次清单的股票池。</p>
        <button type="submit" className={primaryButton} disabled={!selected}>
          {preview.isPending ? '检查行情中…' : '只读预览'}
        </button>
      </fieldset>
      {start.isError && <p role="alert" className="text-sm text-danger">{message(start.error)}</p>}
      {preview.isError && <p role="alert" className="text-sm text-danger">{message(preview.error)}</p>}
    </form>}
    {config && preview.data && <div className="space-y-2 border-t border-border pt-3 text-sm">
      <p>{preview.data.group_name} · {preview.data.symbols.length} 只可识别 A 股</p>
      {preview.data.excluded.length > 0 && <p className="break-words text-secondary">已排除 {preview.data.excluded.join('、')}</p>}
      {preview.data.message && <p role="status" className="text-secondary">{preview.data.message}</p>}
      {preview.data.missing.length > 0 && <p className="break-words text-secondary">缺行情 {preview.data.missing.join('、')}</p>}
      <div className="flex flex-wrap gap-2">
        {!preview.data.plan && preview.data.symbols.length > 0 && preview.data.symbols.length <= 50 &&
          <button type="button" className={button} disabled={prepare.isPending || preview.isPending}
            onClick={() => prepare.mutate(preview.data.missing.length ? preview.data.missing : preview.data.symbols)}>
            {prepare.isPending ? '正在检查补齐…' : '补齐所选分组行情'}
          </button>}
        {preview.data.plan && <button type="button" className={primaryButton} disabled={start.isPending}
          onClick={() => start.mutate(config)}>
          {start.isPending ? '正在建立模拟账户…' : '启用模拟对照'}
        </button>}
        <button type="button" className={button} onClick={() => {
          const settings = Object.fromEntries([...fields, ...costs].map(item => [item.name, config[item.name]]))
          downloadBlob(new Blob([JSON.stringify({ format: 'tsp-watchlist-config-v1', settings }, null, 2)],
            { type: 'application/json' }), 'tsp-watchlist-config.json')
        }}>导出参数模板</button>
      </div>
      {prepare.isError && <p role="alert" className="text-danger">{message(prepare.error)}</p>}
      {prepare.data?.results.filter(row => row.status !== 'ready').map(row =>
        <p key={row.symbol} className="text-secondary">{row.symbol} · {row.message}</p>)}
    </div>}
  </section>
  {config && preview.data?.plan && <Decisions plan={preview.data.plan} names={preview.data.names} outcomes={{}} arm="rules" preview />}
  <Research config={config && preview.data?.symbols.length ? config : null} />
  </>
}
