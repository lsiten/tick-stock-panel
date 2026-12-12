import { useEffect, useRef, useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Link, useSearchParams } from 'react-router-dom'
import { api } from '@/lib/api'
import { QK } from '@/lib/queryKeys'
import { wikiApi } from './api'
import type { Sample, WikiPair, WikiRun } from './api'
import { RunReview } from './RunReview'
import { button, Failure, field, label, panel, primary } from './shared'

function useMounted() {
  const mounted = useRef(false)
  useEffect(() => {
    mounted.current = true
    return () => { mounted.current = false }
  }, [])
  return mounted
}

function NewPair({ page, select }: { readonly page: string | null; readonly select: (id: string) => void }) {
  const mounted = useMounted()
  const [asset, setAsset] = useState<'stock' | 'etf'>('stock')
  const [symbol, setSymbol] = useState('')
  const [strategy, setStrategy] = useState('')
  const [hypothesis, setHypothesis] = useState('')
  const qc = useQueryClient()
  const strategies = useQuery({
    queryKey: [...QK.strategyWiki, 'strategies', asset],
    queryFn: () => api.strategyList(asset, '1d', true),
  })
  const create = useMutation({
    mutationFn: () => wikiApi.createPair({
      symbol: symbol.trim().toUpperCase(), strategy_id: strategy, hypothesis, asset_type: asset, page_slug: page,
    }),
    onSuccess: async item => {
      await qc.invalidateQueries({ queryKey: [...QK.strategyWiki, 'pairs'] })
      if (mounted.current) select(item.id)
    },
  })
  return <form className={`${panel} space-y-3`} onSubmit={event => { event.preventDefault(); create.mutate() }}>
    <h2 className="text-lg font-semibold">新建标的与策略配对</h2>
    {page && <p className="break-words text-sm text-secondary">关联条目 {page}</p>}
    <div className="grid gap-3 sm:grid-cols-2">
      <label className={label}>资产类型<select className={field} value={asset} onChange={event => {
        setAsset(event.target.value === 'etf' ? 'etf' : 'stock'); setStrategy('')
      }}>
        <option value="stock">A 股</option><option value="etf">ETF</option>
      </select></label>
      <label className={label}>标的代码
        <input className={field} value={symbol} placeholder="例如 600406.SH" required pattern="[0-9]{6}\.(?:[Ss][HhZz]|[Bb][Jj])" maxLength={9} onChange={event => setSymbol(event.target.value)} />
      </label>
    </div>
    <label className={label}>选择日线策略
      <select className={field} required value={strategy} disabled={strategies.isPending} onChange={event => setStrategy(event.target.value)}>
        <option value="">{strategies.isPending ? '正在读取策略…' : '选择策略'}</option>
        {strategies.data?.strategies.map(item => <option key={item.id} value={item.id}>{item.name}</option>)}
      </select>
    </label>
    {strategies.isError && <Failure error={strategies.error} retry={() => void strategies.refetch()} />}
    {strategies.data?.strategies.length === 0 && <Link className={button} to="/settings?tab=import">导入策略</Link>}
    <label className={label}>要验证的假设
      <textarea className={`${field} py-2`} required value={hypothesis} rows={3} maxLength={8000} onChange={event => setHypothesis(event.target.value)} />
    </label>
    <button className={primary} disabled={create.isPending || !strategy || !hypothesis.trim()}>
      {create.isPending ? '创建中…' : '创建配对'}
    </button>
    {create.isError && <Failure error={create.error} />}
  </form>
}

function parseParams(text: string): Record<string, string | boolean | number> {
  const decoded: unknown = JSON.parse(text)
  if (!decoded || typeof decoded !== 'object' || Array.isArray(decoded)) throw new TypeError('参数需要是 JSON 对象')
  const params: Record<string, string | boolean | number> = {}
  for (const [key, value] of Object.entries(decoded)) {
    if (typeof value !== 'string' && typeof value !== 'boolean' && (typeof value !== 'number' || !Number.isFinite(value))) {
      throw new TypeError(`参数 ${key} 需要是文字、布尔值或有限数字`)
    }
    Object.defineProperty(params, key, { value, enumerable: true })
  }
  return params
}

function RunForm({ pair, runs, onComplete }: {
  readonly pair: WikiPair
  readonly runs: readonly WikiRun[]
  readonly onComplete: (run: WikiRun) => void
}) {
  const isPilot = pair.strategy_id === 'custom_cge_left_pullback'
  const [sample, setSample] = useState<Sample>('development')
  const [baseline, setBaseline] = useState('')
  const [start, setStart] = useState('')
  const [end, setEnd] = useState('')
  const [runId, setRunId] = useState('')
  const [holdoutPlan, setHoldoutPlan] = useState('')
  const [params, setParams] = useState(isPilot ? '{\n  "drawdown_ratio": 0.20\n}' : '{}')
  const [strong, setStrong] = useState(isPilot)
  const [exposure, setExposure] = useState(isPilot ? '10' : '20')
  const run = useMutation({
    mutationFn: async () => {
      const spec = { start, end, params: parseParams(params), strong, exposure: Number(exposure) / 100 }
      const reference = runs.find(item => item.sample === 'development')
      const plan = sample === 'holdout' ? await wikiApi.sealHoldout(pair.id, {
        ...spec, reference_run_id: reference?.run_id,
      }) : null
      const planId = plan?.id ?? null
      setHoldoutPlan(planId ?? '')
      const result = await wikiApi.researchRun({
        pair, ...spec, params: plan?.effective_params ?? spec.params, execution: plan?.execution_config ?? undefined,
      })
      if (!result.run_id || result.evidence?.persistence?.status !== 'saved') {
        throw new Error('没有可归档的回测证据，请核查策略、行情覆盖或使用原回测页查看详情。')
      }
      setRunId(result.run_id)
      return wikiApi.attach(pair.id, {
        run_id: result.run_id, sample, baseline_run_id: baseline || null, holdout_plan_id: planId,
      })
    },
    onSuccess: item => { setRunId(''); onComplete(item) },
  })
  const attach = useMutation({
    mutationFn: () => wikiApi.attach(pair.id, {
      run_id: runId.trim(), sample, baseline_run_id: baseline || null,
      holdout_plan_id: sample === 'holdout' ? holdoutPlan || null : null,
    }),
    onSuccess: item => { setRunId(''); onComplete(item) },
  })
  const busy = run.isPending || attach.isPending
  return <div className={`${panel} space-y-4`}>
    <form className="space-y-3" onSubmit={event => { event.preventDefault(); if (!busy) run.mutate() }}>
      <h2 className="text-lg font-semibold">运行单标的回测</h2>
      <fieldset disabled={busy} className="space-y-3">
        <div className="grid gap-3 sm:grid-cols-2">
          <label className={label}>样本用途<select className={field} value={sample} onChange={event => {
            setSample(event.target.value === 'holdout' ? 'holdout' : 'development'); setBaseline('')
          }}><option value="development">调试样本</option><option value="holdout">留出样本</option></select></label>
          <label className={label}>基线回测<select className={field} value={baseline} onChange={event => {
            const selected = runs.find(item => item.run_id === event.target.value)
            setBaseline(event.target.value)
            if (selected) {
              setStart(selected.evidence.config.start)
              setEnd(selected.evidence.config.end)
              setParams(JSON.stringify(selected.evidence.config.params ?? {}, null, 2))
              setExposure(String(selected.evidence.config.max_exposure_pct * 100))
              setStrong(Boolean(selected.evidence.config.regime_filter))
            }
          }}>
            <option value="">本次作为独立记录</option>
            {runs.filter(item => item.sample === sample).map(item => <option key={item.run_id} value={item.run_id}>
              {item.run_id} · {item.evidence.config.start} 至 {item.evidence.config.end}
            </option>)}
          </select></label>
          <label className={label}>开始日期<input className={field} type="date" required value={start} onChange={event => setStart(event.target.value)} /></label>
          <label className={label}>结束日期<input className={field} type="date" required value={end} min={start || undefined} onChange={event => setEnd(event.target.value)} /></label>
          <label className={label}>敞口上限（%）<input className={field} type="number" min="1" max="100" step="any" required value={exposure} onChange={event => setExposure(event.target.value)} /></label>
          <label className="flex min-h-11 items-center gap-2 self-end text-sm text-secondary">
            <input type="checkbox" className="size-4 accent-accent" checked={strong} onChange={event => setStrong(event.target.checked)} />只在偏强或强势市场开仓
          </label>
        </div>
        <label className={label}>策略参数（JSON）
          <textarea className={`${field} py-2 font-mono`} value={params} rows={3} onChange={event => setParams(event.target.value)} />
        </label>
        {baseline && <p className="text-sm text-secondary">
          已带入基线的区间、参数和敞口。本页使用固定成交设置与费用默认值；原基线的成本、价格或过滤口径若不同，可在<a className="text-accent underline underline-offset-4" href="/backtest">回测页</a>按证据配置重跑。
        </p>}
        <p className="text-sm text-secondary">按前复权日线出信号，入场用次日开盘。止损、止盈和超期退出按撮合引擎规则执行。</p>
        <button className={primary} disabled={busy}>{run.isPending ? '正在运行并归档…' : sample === 'holdout' ? '冻结参数并运行' : '运行并归档'}</button>
      </fieldset>
      {run.isError && <Failure error={run.error} />}
    </form>
    <form className="space-y-2 border-t border-border pt-3" onSubmit={event => { event.preventDefault(); if (runId.trim() && !busy) attach.mutate() }}>
      <label className={label}>归档已有回测编号
        <input className={field} value={runId} required maxLength={64} onChange={event => setRunId(event.target.value)} />
      </label>
      {sample === 'holdout' && <label className={label}>留出计划编号
        <input className={field} value={holdoutPlan} required maxLength={36} onChange={event => setHoldoutPlan(event.target.value)} />
      </label>}
      <button className={button} disabled={busy || !runId.trim()}>{attach.isPending ? '归档中…' : '关联该回测'}</button>
      {attach.isError && <Failure error={attach.error} />}
    </form>
  </div>
}

function PairLab({ pair, strategyName, openWiki }: {
  readonly pair: WikiPair
  readonly strategyName: string
  readonly openWiki: (slug: string) => void
}) {
  const mounted = useMounted()
  const [search, setSearch] = useSearchParams()
  const selected = search.get('run')
  function setSelected(run: string) {
    setSearch(previous => { const next = new URLSearchParams(previous); next.set('pair', pair.id); next.set('run', run); return next })
  }
  const qc = useQueryClient()
  const key = [...QK.strategyWiki, 'runs', pair.id] as const
  const runs = useQuery({ queryKey: key, queryFn: () => wikiApi.runs(pair.id) })
  const record = runs.data?.find(item => item.run_id === selected) ?? runs.data?.[0]
  return <section className="space-y-4">
    <div className={`${panel} space-y-2`}>
      <h2 className="break-words text-xl font-semibold">{pair.symbol} · {strategyName}</h2>
      <p className="whitespace-pre-wrap break-words text-sm text-secondary">{pair.hypothesis}</p>
      {pair.page_slug && <button type="button" className={button} onClick={() => { if (pair.page_slug) openWiki(pair.page_slug) }}>查看相关条目</button>}
    </div>
    {runs.isPending && <p role="status" className={panel}>正在读取回测记录…</p>}
    {runs.isError && <Failure error={runs.error} retry={() => void runs.refetch()} />}
    {runs.data && <div className="grid items-start gap-4 lg:grid-cols-[minmax(0,1fr)_minmax(0,1fr)]">
      <RunForm pair={pair} runs={runs.data} onComplete={run => {
        qc.setQueryData<WikiRun[]>(key, previous => [run, ...(previous ?? []).filter(item => item.run_id !== run.run_id)])
        if (mounted.current) setSelected(run.run_id)
        void qc.invalidateQueries({ queryKey: QK.strategyWiki })
      }} />
      <div className="min-w-0 space-y-3">
        {record ? <>
          <label className={label}>回测记录
            <select className={field} value={record.run_id} onChange={event => setSelected(event.target.value)}>
              {runs.data.map(item => <option key={item.run_id} value={item.run_id}>{item.run_id} · {item.evidence.config.start} 至 {item.evidence.config.end}</option>)}
            </select>
          </label>
          <RunReview key={record.run_id} pairId={pair.id} run={record} />
        </> : <p className={panel}>这个配对还没有回测证据。</p>}
      </div>
    </div>}
  </section>
}

export function Research({ page, openWiki }: { readonly page: string | null; readonly openWiki: (slug: string) => void }) {
  const [search, setSearch] = useSearchParams()
  const selected = search.get('pair')
  const pairs = useQuery({ queryKey: [...QK.strategyWiki, 'pairs'], queryFn: wikiApi.pairs })
  const strategies = useQuery({
    queryKey: [...QK.strategyWiki, 'strategies', 'all'],
    queryFn: () => api.strategyList(undefined, '1d', true),
  })
  const first = page ? pairs.data?.find(item => item.page_slug === page) : pairs.data?.[0]
  const pair = selected == null ? first : pairs.data?.find(item => item.id === selected)
  function name(id: string) {
    return strategies.data?.strategies.find(item => item.id === id)?.name ?? id
  }
  function setSelected(id: string) {
    setSearch(previous => {
      const next = new URLSearchParams(previous)
      next.set('pair', id)
      next.delete('run')
      return next
    })
  }
  if (pairs.isPending) return <p className={panel} role="status">正在读取研究配对…</p>
  if (pairs.isError) return <Failure error={pairs.error} retry={() => void pairs.refetch()} />
  return <div className="space-y-4">
    <label className={`${label} max-w-xl`}>研究配对
      <select className={field} value={pair?.id ?? ''} onChange={event => setSelected(event.target.value)}>
        <option value="">新建配对</option>
        {pairs.data.map(item => <option key={item.id} value={item.id}>{item.symbol} · {name(item.strategy_id)}</option>)}
      </select>
    </label>
    {pair ? <PairLab key={pair.id} pair={pair} strategyName={name(pair.strategy_id)} openWiki={openWiki} /> : <NewPair page={page} select={setSelected} />}
  </div>
}
