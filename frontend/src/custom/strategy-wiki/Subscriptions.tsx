import { useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Link } from 'react-router-dom'
import { request } from '@/lib/api'
import { QK } from '@/lib/queryKeys'
import { button, Failure, field, label, panel, primary, utcDate } from './shared'

interface CreatorInput {
  readonly title: string
  readonly url: string
  readonly interval_hours: number
  readonly enabled: boolean
}

interface Creator extends CreatorInput {
  readonly id: string
  readonly checked_at: string | null
  readonly outcome: string | null
  readonly next_check: string | null
}

interface Work {
  readonly id: string
  readonly title: string
  readonly status: 'queued' | 'ignored' | 'published' | 'review' | 'retry'
  readonly page_slug: string | null
  readonly detail: string | null
}

interface Proposal {
  readonly title: string
  readonly scope: string
  readonly body: string
  readonly locator: string
}

interface Dashboard {
  readonly creators: readonly Creator[]
  readonly works: readonly Work[]
  readonly queue?: { readonly pending: number; readonly overdue: number; readonly oldest_at: string | null }
  readonly historical_counts?: Readonly<Record<string, number>>
  readonly history_progress?: Readonly<Record<string, { pages: number; reached_end: boolean }>>
  readonly capabilities: {
    readonly browser: boolean
    readonly schedule: boolean
    readonly transcriber: boolean
    readonly model: boolean
  }
}

const key = [...QK.strategyWiki, 'subscriptions'] as const
const base = '/api/strategy-wiki/subscriptions'
const statuses: Record<Work['status'], string> = {
  queued: '等待转写和筛选',
  ignored: '策略无关',
  published: '已收入 Wiki',
  review: '待核对',
  retry: '等待重试',
}

function CreatorList({ dashboard }: { readonly dashboard: Dashboard }) {
  const qc = useQueryClient()
  const check = useMutation({
    mutationFn: (id: string) => request<{ added: number; status: string }>(`${base}/${encodeURIComponent(id)}/check`, {
      method: 'POST', timeoutMs: 75_000, quiet: true,
    }),
    onSuccess: () => qc.invalidateQueries({ queryKey: key }),
  })
  const toggle = useMutation({
    mutationFn: (entry: Creator) => save({ title: entry.title, url: entry.url, interval_hours: entry.interval_hours, enabled: !entry.enabled }),
    onSuccess: () => qc.invalidateQueries({ queryKey: key }),
  })
  const backfill = useMutation({
    mutationFn: (id: string) => request<{ added: number; remaining: number }>(
      `${base}/${encodeURIComponent(id)}/backfill`, { method: 'POST', quiet: true },
    ),
    onSuccess: () => qc.invalidateQueries({ queryKey: key }),
  })
  const scanHistory = useMutation({
    mutationFn: (id: string) => request<{ added: number; pages: number; reached_end: boolean }>(
      `${base}/${encodeURIComponent(id)}/history-scan`, { method: 'POST', timeoutMs: 110_000, quiet: true },
    ),
    onSuccess: () => qc.invalidateQueries({ queryKey: key }),
  })
  const ready = dashboard.capabilities
  return <>
    {(!ready.browser || !ready.schedule || !ready.transcriber || !ready.model) && <p role="status" className="text-sm text-secondary">
      缺少 {[!ready.browser && '本机 Ego Browser', !ready.schedule && '任务调度', !ready.transcriber && '本机转写环境', !ready.model && 'AI 模型配置'].filter(Boolean).join('、')}。
      作品会继续排队。
    </p>}
    {check.isError && <Failure error={check.error} />}
    {toggle.isError && <Failure error={toggle.error} />}
    {backfill.isError && <Failure error={backfill.error} />}
    {scanHistory.isError && <Failure error={scanHistory.error} />}
    {scanHistory.isSuccess && <p role="status" className="text-sm text-secondary">
      历史扫描发现 {scanHistory.data.added} 条作品。
      {scanHistory.data.reached_end ? '已读到页面底部。' : '可继续向前扫描，或先补录已发现作品。'}
    </p>}
    {backfill.isSuccess && <p role="status" className="text-sm text-secondary">
      已将 {backfill.data.added} 条历史作品加入筛选队列，剩余 {backfill.data.remaining} 条已发现作品。
    </p>}
    {check.isSuccess && <p role="status" className="text-sm text-secondary">
      {check.data.status === 'busy' ? '已有本机检查正在运行。' : check.data.status === 'checked' ? '检查完成，结果见下方博主。' : '本次没有完成检查，请查看博主状态。'}
    </p>}
    {dashboard.creators.length === 0
      ? <p className="text-sm text-secondary">还未添加博主。</p>
      : <ul className="divide-y divide-border">
          {dashboard.creators.map(entry => <li key={entry.id} className="flex flex-wrap items-start justify-between gap-3 py-3">
            <div className="min-w-0 space-y-1">
              <a target="_blank" rel="noreferrer" href={entry.url} className="break-words font-medium text-accent underline-offset-4 hover:underline">{entry.title}</a>
              <p className="text-sm text-secondary">
                {entry.enabled ? `每 ${entry.interval_hours} 小时检查` : '已暂停'}
                {entry.checked_at && <> · 最近 {utcDate(entry.checked_at)}</>}
                {entry.enabled && entry.next_check && <> · 下次 {utcDate(entry.next_check)}</>}
              </p>
              {entry.outcome && <p className="text-sm text-secondary">{entry.outcome}</p>}
            </div>
            <div className="flex flex-wrap gap-2">
              <button type="button" className={button} disabled={check.isPending || !entry.enabled || !ready.schedule || !ready.browser} onClick={() => check.mutate(entry.id)}>
                {check.isPending && check.variables === entry.id ? '检查中…' : '现在检查'}
              </button>
              <button type="button" className={button} disabled={toggle.isPending} onClick={() => toggle.mutate(entry)}>
                {entry.enabled ? '暂停' : '恢复'}
              </button>
              {!!dashboard.historical_counts?.[entry.id] && <button type="button" className={button}
                disabled={backfill.isPending || !entry.enabled} onClick={() => backfill.mutate(entry.id)}>
                补录已发现作品（{dashboard.historical_counts[entry.id]}）
              </button>}
              {!dashboard.history_progress?.[entry.id]?.reached_end && <button type="button" className={button}
                disabled={scanHistory.isPending || !entry.enabled || !ready.schedule || !ready.browser}
                onClick={() => scanHistory.mutate(entry.id)}>
                {scanHistory.isPending && scanHistory.variables === entry.id ? '正在读取历史…' : '扫描更早作品'}
              </button>}
            </div>
          </li>)}
        </ul>}
  </>
}

function save(input: CreatorInput) {
  return request<Creator>(base, { method: 'PUT', body: JSON.stringify(input), quiet: true })
}

function WorkReviewActions({ work }: { readonly work: Work }) {
  const qc = useQueryClient()
  const [open, setOpen] = useState(false)
  const [edit, setEdit] = useState<Proposal>()
  const url = `${base}/works/${encodeURIComponent(work.id)}`
  const details = useQuery({
    queryKey: [...key, 'review', work.id], enabled: open, retry: false,
    queryFn: () => request<{ transcript: string; proposal: Proposal }>(url, { quiet: true }),
  })
  const submit = useMutation({
    mutationFn: (action: 'approve' | 'ignore' | 'retry') => request<{ updated: boolean }>(url, {
      method: 'POST', quiet: true,
      body: JSON.stringify({ action, ...(action === 'approve' && { proposal: { ...proposal, decision: 'strategy' } }) }),
    }),
    onSuccess: async () => {
      setOpen(false)
      setEdit(undefined)
      await qc.invalidateQueries({ queryKey: QK.strategyWiki })
    },
  })
  const proposal = edit ?? details.data?.proposal
  if (!['queued', 'review', 'retry'].includes(work.status)) return null
  const inputs = [
    ['title', '条目标题', 120], ['scope', '适用范围', 120], ['locator', '转写时间范围', 120],
  ] as const
  return <div className="space-y-2">
    <div className="flex flex-wrap gap-2">
      {work.status === 'review' && <button type="button" className={button} aria-expanded={open} onClick={() => setOpen(!open)}>{open ? '收起核对' : '人工核对'}</button>}
      {work.status !== 'queued' && <button type="button" className={button} disabled={submit.isPending} onClick={() => submit.mutate('retry')}>重新处理</button>}
      <button type="button" className={button} disabled={submit.isPending} onClick={() => submit.mutate('ignore')}>忽略</button>
    </div>
    {submit.isError && <Failure error={submit.error} />}
    {open && details.isPending && <p role="status">正在读取转写…</p>}
    {open && details.isError && <Failure error={details.error} />}
    {open && proposal && details.data && <form className="space-y-2" onSubmit={event => {
      event.preventDefault()
      if (!submit.isPending) submit.mutate('approve')
    }}>
      <details className="rounded-input border border-border p-2">
        <summary className="cursor-pointer">查看带时间戳的转写</summary>
        <pre className="mt-2 max-h-60 overflow-auto whitespace-pre-wrap break-words text-xs">{details.data.transcript}</pre>
      </details>
      {inputs.map(([name, caption, length]) => <label className={label} key={name}>{caption}
        <input className={field} required maxLength={length} value={proposal[name]}
          onChange={event => setEdit({ ...proposal, [name]: event.target.value })} />
      </label>)}
      <label className={label}>策略经验
        <textarea className={field} rows={4} required maxLength={6500} value={proposal.body}
          onChange={event => setEdit({ ...proposal, body: event.target.value })} />
      </label>
      <button type="submit" className={primary} disabled={submit.isPending}>确认收录</button>
    </form>}
  </div>
}

export function Subscriptions() {
  const [url, setUrl] = useState('')
  const qc = useQueryClient()
  const query = useQuery({ queryKey: key, queryFn: () => request<Dashboard>(base, { quiet: true }), refetchInterval: 30_000 })
  const add = useMutation({
    mutationFn: () => request<Creator>(base, {
      method: 'POST', body: JSON.stringify({ url }), timeoutMs: 65_000, quiet: true,
    }),
    onSuccess: async () => { setUrl(''); await qc.invalidateQueries({ queryKey: key }) },
  })
  return <div className="grid items-start gap-4 lg:grid-cols-[minmax(16rem,1fr)_minmax(0,1.8fr)]">
    <form className={`${panel} space-y-3`} onSubmit={event => { event.preventDefault(); if (!add.isPending) add.mutate() }}>
      <h2 className="text-lg font-semibold">关注抖音博主</h2>
      <fieldset className="space-y-3" disabled={add.isPending}>
        <label className={label}>抖音链接
          <input className={field} required maxLength={2048} value={url} onChange={event => setUrl(event.target.value)} placeholder="粘贴主页、视频链接或分享文案" />
        </label>
        <button type="submit" className={primary} disabled={!url.trim()}>{add.isPending ? '正在识别博主…' : '添加关注'}</button>
      </fieldset>
      {add.isError && <Failure error={add.error} />}
      {add.isSuccess && <p role="status" className="text-sm text-secondary">已关注 {add.data.title}{add.data.enabled ? '' : '（已暂停）'}。</p>}
      <div className="space-y-1 text-sm text-secondary">
        <p>首次检查记录历史作品。</p>
        <p>之后仅收录策略相关视频。</p>
      </div>
    </form>
    <div className="min-w-0 space-y-4">
      <section className={`${panel} space-y-3`}>
        <h2 className="text-lg font-semibold">已关注的博主</h2>
        {query.isPending && <p role="status" className="text-sm text-secondary">正在读取名单…</p>}
        {query.isError && <Failure error={query.error} retry={() => void query.refetch()} />}
        {query.data && <CreatorList dashboard={query.data} />}
      </section>
      <section className={`${panel} space-y-3`}>
        <h2 className="text-lg font-semibold">作品处理</h2>
        {query.data?.queue && <p className="text-sm text-secondary">
          {query.data.queue.pending} 件待处理 · {query.data.queue.overdue} 位博主已到检查时间
          {query.data.queue.oldest_at && <> · 最早入队 {utcDate(query.data.queue.oldest_at)}</>}
        </p>}
        {query.data?.works.length === 0 && <p className="text-sm text-secondary">当前还没有新作品进入处理队列。</p>}
        {!!query.data?.works.length && <ul className="divide-y divide-border">
          {query.data.works.map(item => <li className="min-w-0 space-y-1 py-3 text-sm" key={item.id}>
            <a className="break-words font-medium" target="_blank" rel="noreferrer" href={`https://www.douyin.com/video/${item.id}`}>{item.title}</a>
            <p role="status" className="text-secondary">{statuses[item.status]}{item.detail ? ` · ${item.detail}` : ''}</p>
            {item.page_slug && <Link className="text-accent underline-offset-4 hover:underline" to={`?page=${encodeURIComponent(item.page_slug)}`}>打开经验条目</Link>}
            <WorkReviewActions work={item} />
          </li>)}
        </ul>}
      </section>
    </div>
  </div>
}
