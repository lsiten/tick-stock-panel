import { useEffect, useMemo, useRef, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { Link } from 'react-router-dom'
import { MarkdownRenderer } from '@/components/financials/MarkdownRenderer'
import { QK } from '@/lib/queryKeys'
import { wikiApi } from './api'
import type { WikiPage, WikiSource } from './api'
import { button, Failure, field, label, panel, primary, utcDate } from './shared'

function PageHistory({ slug }: { readonly slug: string }) {
  const [open, setOpen] = useState(false)
  const history = useQuery({
    queryKey: [...QK.strategyWiki, 'history', slug],
    queryFn: () => wikiApi.history(slug),
    enabled: open,
  })
  return <details onToggle={event => setOpen(event.currentTarget.open)} className="border-t border-border pt-3">
    <summary className="cursor-pointer text-sm text-secondary">历史版本</summary>
    {open && history.isPending && <p role="status" className="text-sm text-secondary">正在读取版本…</p>}
    {history.isError && <Failure error={history.error} retry={() => void history.refetch()} />}
    {history.data?.map(page => <details key={page.revision} className="mt-2">
      <summary className="cursor-pointer text-sm">第 {page.revision} 版 · {utcDate(page.updated_at)}</summary>
      <MarkdownRenderer content={page.body} />
    </details>)}
  </details>
}

function Article({ page, sources, pages, select }: {
  readonly page: WikiPage
  readonly sources: readonly WikiSource[]
  readonly pages: readonly WikiPage[]
  readonly select: (slug: string) => void
}) {
  return <article className={`${panel} space-y-4 break-words`}>
    <div className="space-y-1.5">
      <h2 className="text-xl font-semibold">{page.title}</h2>
      <p className="text-sm text-secondary">{page.scope} · 第 {page.revision} 版</p>
    </div>
    <div className="max-sm:[&_p]:text-[length:1.0625rem] max-sm:[&_p]:leading-7"><MarkdownRenderer content={page.body} /></div>
    <section className="border-t border-border pt-3">
      <h3 className="mb-2 font-semibold">来源与定位</h3>
      <ul className="space-y-2 text-sm text-secondary">
        {page.citations.map((citation, index) => {
          const source = sources.find(item => item.id === citation.source_id)
          return <li key={`${citation.source_id}-${index}`}>
            <Link className="text-accent underline-offset-4 hover:underline" to={`?view=sources&source=${encodeURIComponent(citation.source_id)}`}>
              {source?.title ?? '归档资料'}
            </Link>
            <span> · {citation.locator}</span>
            {source?.url && <a className="ml-2 underline underline-offset-4" target="_blank" rel="noreferrer" href={source.url}>原链接</a>}
          </li>
        })}
      </ul>
    </section>
    {!!page.related.length && <section>
      <h3 className="mb-2 font-semibold">相关条目</h3>
      <div className="flex flex-wrap gap-2">
        {page.related.map(slug => <button key={slug} className={button} type="button" onClick={() => select(slug)}>
          {pages.find(item => item.slug === slug)?.title ?? slug}
        </button>)}
      </div>
    </section>}
    <Link className={primary} to={`?view=research&page=${encodeURIComponent(page.slug)}`}>用于单股策略调试</Link>
    <PageHistory key={page.slug} slug={page.slug} />
  </article>
}

export function Library({ page, select }: {
  readonly page: string | null
  readonly select: (slug: string) => void
}) {
  const [term, setTerm] = useState('')
  const list = useRef<HTMLUListElement>(null)
  const pages = useQuery({ queryKey: [...QK.strategyWiki, 'pages'], queryFn: () => wikiApi.pages('') })
  const sources = useQuery({ queryKey: [...QK.strategyWiki, 'sources'], queryFn: wikiApi.sources })
  const filtered = useMemo(() => {
    const words = term.trim().toLowerCase().split(/\s+/)
    return (pages.data ?? []).filter(item =>
      words.every(word => `${item.title} ${item.slug} ${item.scope} ${item.body}`.toLowerCase().includes(word)))
  }, [pages.data, term])
  const selected = filtered.find(item => item.slug === page) ?? filtered[0]
  const selectedSlug = selected?.slug
  useEffect(() => {
    const scroller = list.current
    const row = scroller?.querySelector<HTMLElement>('[aria-current="true"]')
    if (scroller && row && (row.offsetTop < scroller.scrollTop
      || row.offsetTop + row.offsetHeight > scroller.scrollTop + scroller.clientHeight)) {
      scroller.scrollTop = row.offsetTop
    }
  }, [selectedSlug])

  if (pages.isPending) return <p role="status" className={panel}>正在读取 Wiki 条目…</p>
  if (pages.isError) return <Failure error={pages.error} retry={() => void pages.refetch()} />
  if (!pages.data.length) return <div className={panel}>
    <h2 className="mb-2 font-semibold">还没有经验条目</h2>
    <Link className={button} to="?view=sources">录入资料或导入 Wiki</Link>
  </div>

  return <div className="grid items-start gap-4 md:grid-cols-[minmax(13rem,1fr)_minmax(0,2.4fr)]">
    <section className={`${panel} space-y-3`} aria-label="搜索条目">
      <label className={label}>搜索条目
        <input className={field} type="search" value={term} onChange={event => setTerm(event.target.value)} />
      </label>
      <p className="text-xs text-secondary" aria-live="polite">{filtered.length} 条</p>
      <ul ref={list} className="relative max-h-52 divide-y divide-border overflow-y-auto md:max-h-[32rem]">
        {filtered.map(item => <li key={item.slug}>
          <button type="button" onClick={() => select(item.slug)} aria-current={item.slug === selected?.slug ? 'true' : undefined}
            className={`min-h-11 w-full break-words rounded px-2 py-2 text-left text-sm focus-visible:ring-2 focus-visible:ring-accent ${item.slug === selected?.slug ? 'bg-accent/15 font-semibold text-foreground' : 'text-secondary hover:bg-surface'}`}>
            {item.title}
          </button>
        </li>)}
      </ul>
    </section>
    <div className="min-w-0 space-y-3">
      {sources.isError && <Failure error={sources.error} retry={() => void sources.refetch()} />}
      {!sources.isError && sources.isPending && <p role="status" className="text-sm text-secondary">正在读取资料索引…</p>}
      {selected ? <Article page={selected} sources={sources.data ?? []} pages={pages.data} select={slug => { setTerm(''); select(slug) }} />
        : <p className={panel}>没有匹配条目。可以换一个关键词。</p>}
    </div>
  </div>
}
