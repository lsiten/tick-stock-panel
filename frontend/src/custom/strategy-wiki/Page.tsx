import { useSearchParams } from 'react-router-dom'
import { BookOpen, FileText, FlaskConical, Rss } from 'lucide-react'
import { PageHeader } from '@/components/PageHeader'
import { toggleAssistant } from '@/custom/assistant/store'
import { Library } from './Library'
import { Research } from './Research'
import { Sources } from './Sources'
import { Subscriptions } from './Subscriptions'

const views = [
  { id: 'library', name: '经验条目', icon: BookOpen },
  { id: 'research', name: '单股策略调试', icon: FlaskConical },
  { id: 'sources', name: '资料与维护', icon: FileText },
  { id: 'subscriptions', name: '博主关注', icon: Rss },
] as const

export function StrategyWikiPage() {
  const [params, setParams] = useSearchParams()
  const active = views.find(view => view.id === params.get('view'))?.id ?? 'library'

  return <div className="min-h-full">
    <PageHeader className="pl-14 md:pl-5" title="策略 Wiki" subtitle="有出处的交易经验与单股策略回测" />
    <div className="mx-auto max-w-6xl space-y-4 p-3 sm:p-6">
      <nav aria-label="策略 Wiki 导航" className="flex flex-wrap gap-2">
        {views.map(({ id, name, icon: Icon }) => <button
          key={id} type="button" aria-current={active === id ? 'page' : undefined}
          onClick={() => setParams(id === 'library' ? {} : { view: id })}
          className={`flex min-h-11 items-center gap-2 rounded-lg px-3 text-sm focus-visible:ring-2 focus-visible:ring-accent ${active === id ? 'bg-accent/15 font-semibold text-foreground' : 'text-secondary hover:bg-surface hover:text-foreground'}`}
        ><Icon size={16} aria-hidden="true" />{name}</button>)}
        <button type="button" className="min-h-11 rounded-lg px-3 text-sm text-secondary hover:bg-surface focus-visible:ring-2 focus-visible:ring-accent md:hidden" onClick={toggleAssistant}>AI 助手</button>
      </nav>
      {active === 'library' && <Library page={params.get('page')} select={page => setParams({ page })} />}
      {active === 'sources' && <Sources />}
      {active === 'subscriptions' && <Subscriptions />}
      {active === 'research' && <Research page={params.get('page')} openWiki={page => setParams({ page })} />}
    </div>
  </div>
}
