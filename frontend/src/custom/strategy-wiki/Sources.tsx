import { useState } from 'react'
import type { SetStateAction } from 'react'
import { useIsMutating, useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { useSearchParams } from 'react-router-dom'
import { QK } from '@/lib/queryKeys'
import { wikiApi } from './api'
import type { WikiEdit, WikiSource } from './api'
import { button, Failure, field, label, panel, primary, utcDate } from './shared'

function Draft({ source }: { readonly source: WikiSource }) {
  const [focus, setFocus] = useState('')
  const [pair, setPair] = useState('')
  const qc = useQueryClient()
  const cacheKey = [...QK.strategyWiki, 'review-draft', source.id] as const
  const mutationKey = [...QK.strategyWiki, 'edit-draft', source.id] as const
  const cached = useQuery({
    queryKey: cacheKey, queryFn: (): WikiEdit[] => [], initialData: [], enabled: false, gcTime: Infinity,
  })
  const edits = cached.data
  function setEdits(next: SetStateAction<WikiEdit[]>) {
    qc.setQueryData<WikiEdit[]>(cacheKey, current => typeof next === 'function' ? next(current ?? []) : next)
  }
  const pairs = useQuery({ queryKey: [...QK.strategyWiki, 'pairs'], queryFn: wikiApi.pairs })
  const propose = useMutation({
    mutationKey,
    mutationFn: () => wikiApi.propose(source.id, focus, pair || null),
    onSuccess: setEdits,
  })
  const save = useMutation({
    mutationKey,
    mutationFn: () => wikiApi.revise(edits),
    onSuccess: async () => {
      setEdits([])
      await qc.invalidateQueries({ queryKey: QK.strategyWiki })
    },
  })
  const busy = useIsMutating({ mutationKey, exact: true }) > 0
  return <section className="space-y-3 border-t border-border pt-4">
    <h3 className="font-semibold">生成并审核 Wiki 草稿</h3>
    <div className="grid gap-3 sm:grid-cols-2">
      <label className={label}>更新关键词
        <input className={field} value={focus} maxLength={120} onChange={event => setFocus(event.target.value)} placeholder="可选，例如 左侧" />
      </label>
      <label className={label}>参考回测配对
        <select className={field} value={pair} onChange={event => setPair(event.target.value)}>
          <option value="">仅使用这份资料</option>
          {pairs.data?.map(item => <option key={item.id} value={item.id}>{item.symbol} · {item.strategy_id}</option>)}
        </select>
      </label>
    </div>
    {pairs.isError && <Failure error={pairs.error} retry={() => void pairs.refetch()} />}
    <p className="text-sm text-secondary">生成时会向已配置模型提交这份资料，选择配对后会同时提交其近期回测摘要和反馈。</p>
    <button type="button" className={primary} disabled={busy || edits.length > 0} onClick={() => { save.reset(); propose.mutate() }}>
      {busy ? '正在处理…' : '生成草稿'}
    </button>
    {propose.isError && <Failure error={propose.error} />}
    {save.isError && <Failure error={save.error} />}
    {save.isSuccess && <p role="status" className="text-sm text-secondary">已保存 {save.data.length} 条 Wiki 版本。</p>}
    {edits.map((edit, index) => <div key={`${edit.slug}-${index}`} className="space-y-3 rounded-lg border border-border p-3">
      <p className="break-words text-sm text-secondary">{edit.slug} · {edit.expected_revision ? `更新第 ${edit.expected_revision} 版` : '新条目'}</p>
      <label className={label}>标题
        <input className={field} value={edit.title} maxLength={120} disabled={busy}
          onChange={event => setEdits(current => current.map((item, i) => i === index ? { ...item, title: event.target.value } : item))} />
      </label>
      <label className={label}>适用范围
        <input className={field} value={edit.scope} maxLength={120} disabled={busy}
          onChange={event => setEdits(current => current.map((item, i) => i === index ? { ...item, scope: event.target.value } : item))} />
      </label>
      <label className={label}>内容
        <textarea className={`${field} py-2`} value={edit.body} rows={7} maxLength={8000} disabled={busy}
          onChange={event => setEdits(current => current.map((item, i) => i === index ? { ...item, body: event.target.value } : item))} />
      </label>
      <p className="break-words text-sm text-secondary">定位 {edit.citations.map(item => item.locator).join(' · ')}</p>
    </div>)}
    {edits.length > 0 && <div className="flex flex-wrap gap-2">
      <button type="button" className={primary} disabled={busy} onClick={() => save.mutate()}>{save.isPending ? '保存中…' : '保存已审核条目'}</button>
      <button type="button" className={button} disabled={busy} onClick={() => setEdits([])}>丢弃草稿</button>
    </div>}
  </section>
}

function Maintenance() {
  const [open, setOpen] = useState(false)
  const lint = useQuery({ queryKey: [...QK.strategyWiki, 'lint'], queryFn: wikiApi.lint, enabled: open })
  const events = useQuery({ queryKey: [...QK.strategyWiki, 'events'], queryFn: wikiApi.events, enabled: open })
  const categories = { broken_sources: '缺失出处', broken_pages: '失效链接', unused_sources: '待处理资料', isolated_pages: '独立条目' }
  const entries = { source_added: '归档资料', page_revised: '保存条目', pair_created: '创建配对', run_attached: '归档回测', feedback_recorded: '记录反馈' }
  return <details className={panel} onToggle={event => setOpen(event.currentTarget.open)}>
    <summary className="cursor-pointer font-semibold">完整性检查和更新日志</summary>
    {open && (lint.isPending || events.isPending) && <p role="status" className="mt-2 text-sm text-secondary">正在检查…</p>}
    {lint.isError && <Failure error={lint.error} retry={() => void lint.refetch()} />}
    {events.isError && <Failure error={events.error} retry={() => void events.refetch()} />}
    {lint.data && <dl className="mt-3 grid gap-2 sm:grid-cols-2">
      {Object.entries(categories).map(([key, value]) => <div key={key} className="min-w-0 text-sm">
        <dt className="font-medium">{value}</dt>
        <dd className="break-all text-secondary">{lint.data[key]?.join('、') || '无'}</dd>
      </div>)}
    </dl>}
    {events.data && <ul className="mt-3 max-h-44 space-y-2 overflow-y-auto text-sm text-secondary">
      {events.data.map((item, i) => <li key={`${item.happened_at}-${i}`} className="break-all">
        {utcDate(item.happened_at)} · {Object.entries(entries).find(([key]) => key === item.kind)?.[1] ?? item.kind} · {item.target}
      </li>)}
      {!events.data.length && <li>暂无更新记录</li>}
    </ul>}
  </details>
}

export function Sources() {
  const [search, setSearch] = useSearchParams()
  const selected = search.get('source') ?? ''
  const [title, setTitle] = useState('')
  const [url, setUrl] = useState('')
  const [content, setContent] = useState('')
  const [file, setFile] = useState<File>()
  const qc = useQueryClient()
  const sources = useQuery({ queryKey: [...QK.strategyWiki, 'sources'], queryFn: wikiApi.sources })
  const source = useQuery({ queryKey: [...QK.strategyWiki, 'source', selected], queryFn: () => wikiApi.source(selected), enabled: Boolean(selected) })
  const create = useMutation({
    mutationFn: () => wikiApi.addSource({ title, url: url.trim() || null, content }),
    onSuccess: async () => {
      setTitle(''); setUrl(''); setContent('')
      await qc.invalidateQueries({ queryKey: QK.strategyWiki })
    },
  })
  const upload = useMutation({
    mutationFn: async (file: File) => {
      if (file.size > 2_000_000) throw new RangeError('Wiki 包不能超过 2 MB')
      const input: unknown = JSON.parse(await file.text())
      return wikiApi.import(input)
    },
    onSuccess: () => qc.invalidateQueries({ queryKey: QK.strategyWiki }),
  })
  return <div className="grid items-start gap-4 lg:grid-cols-[minmax(16rem,1fr)_minmax(0,1.8fr)]">
    <div className="space-y-4">
      <form className={`${panel} space-y-3`} onSubmit={event => { event.preventDefault(); create.mutate() }}>
        <h2 className="text-lg font-semibold">归档原始资料</h2>
        <fieldset disabled={create.isPending} className="space-y-3">
        <label className={label}>标题<input className={field} required maxLength={120} value={title} onChange={event => setTitle(event.target.value)} /></label>
        <label className={label}>原始链接<input className={field} type="url" value={url} onChange={event => setUrl(event.target.value)} /></label>
        <label className={label}>资料正文<textarea className={`${field} py-2`} required rows={6} maxLength={35000} value={content} onChange={event => setContent(event.target.value)} /></label>
        <button className={primary} disabled={create.isPending || !title.trim() || !content.trim()}>{create.isPending ? '归档中…' : '归档资料'}</button>
        </fieldset>
        {create.isSuccess && <button type="button" className={button} onClick={() => setSearch({ view: 'sources', source: create.data.id })}>查看刚归档的资料</button>}
        {create.isError && <Failure error={create.error} />}
      </form>
      <form className={`${panel} space-y-3`} onSubmit={event => { event.preventDefault(); if (file) upload.mutate(file) }}>
        <h2 className="text-lg font-semibold">导入已审核 Wiki</h2>
        <label className={label}>Wiki JSON 包<input className="min-h-11 w-full min-w-0 text-sm file:mr-2 file:min-h-11 file:rounded-lg file:border file:border-border file:bg-surface file:px-3 file:text-foreground" type="file" accept=".json,application/json" onChange={event => { upload.reset(); setFile(event.target.files?.[0]) }} /></label>
        <button type="submit" className={button} disabled={!file || upload.isPending}>{upload.isPending ? '导入中…' : '导入 Wiki 包'}</button>
        {upload.isError && <Failure error={upload.error} />}
        {upload.isSuccess && <p role="status" className="text-sm text-secondary">导入完成 · {upload.data.length} 条</p>}
      </form>
    </div>
    <div className="min-w-0 space-y-4">
      <section className={`${panel} space-y-3`}>
        <h2 className="text-lg font-semibold">归档资料</h2>
        {sources.isPending && <p role="status" className="text-sm text-secondary">正在读取资料…</p>}
        {sources.isError && <Failure error={sources.error} retry={() => void sources.refetch()} />}
        {sources.data && !sources.data.length && <p className="text-sm text-secondary">暂未归档资料。</p>}
        {!!sources.data?.length && <label className={label}>选择资料
          <select className={field} value={selected} onChange={event => setSearch(event.target.value ? { view: 'sources', source: event.target.value } : { view: 'sources' })}>
            <option value="">选择资料</option>
            {sources.data.map(item => <option key={item.id} value={item.id}>{item.title}</option>)}
          </select>
        </label>}
        {selected && source.isPending && <p role="status" className="text-sm text-secondary">正在读取原始资料…</p>}
        {source.isError && <Failure error={source.error} retry={() => void source.refetch()} />}
        {source.data && <>
          <details>
            <summary className="cursor-pointer text-sm font-medium">查看原文</summary>
            <div className="mt-3 max-h-72 overflow-y-auto whitespace-pre-wrap break-words text-sm leading-6 text-secondary">{source.data.content}</div>
          </details>
          <Draft key={source.data.id} source={source.data} />
        </>}
      </section>
      <Maintenance />
    </div>
  </div>
}
