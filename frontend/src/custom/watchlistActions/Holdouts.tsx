import { useLayoutEffect, useRef } from 'react'
import type { FormEvent } from 'react'
import { useMutation, useQuery } from '@tanstack/react-query'
import { useLocation, useSearchParams } from 'react-router-dom'
import { api } from '@/lib/api'
import { cnToday } from '@/lib/kline'
import type { WatchlistHoldoutSummary } from '@/lib/watchlistActionTypes'
import { button, field, message } from './shared'

function statusOf(plan: WatchlistHoldoutSummary) {
  return plan.status ?? (plan.completed ? 'completed' : 'sealed')
}

const statusLabel = {
  sealed: '当前计划', stale: '实现已变更', superseded: '已替换', completed: '已结算',
} satisfies Record<ReturnType<typeof statusOf>, string>

export function Holdouts({ development }: { readonly development: string }) {
  const [search, setSearch] = useSearchParams()
  const location = useLocation()
  const route = useRef(location.key)
  useLayoutEffect(() => {
    route.current = location.key
    return () => { route.current = '' }
  }, [location.key])
  const key = search.get('holdout')?.replaceAll('-', '')
  const plans = useQuery({
    queryKey: ['watchlist-replay', development, 'holdouts'],
    queryFn: () => api.watchlistHoldouts(development),
  })
  const seal = useMutation({ mutationFn: api.sealWatchlistHoldout })
  const evaluate = useMutation({ mutationFn: api.runWatchlistHoldout })
  const active = plans.data?.find(plan => plan.id.replaceAll('-', '') === key)
  const busy = seal.isPending || evaluate.isPending

  function select(id: string, replay?: string) {
    setSearch(previous => {
      const next = new URLSearchParams(previous)
      next.set('holdout', id)
      if (replay) next.set('replay', replay.replaceAll('-', ''))
      return next
    }, { replace: true })
  }

  function freeze(start: string, end: string) {
    if (busy) return
    const launchedFrom = route.current
    seal.mutate({ development_id: development, start, end }, {
      onSuccess: plan => {
        void plans.refetch()
        if (route.current === launchedFrom) select(plan.id)
      },
    })
  }

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const form = new FormData(event.currentTarget)
    freeze(String(form.get('holdout-start')), String(form.get('holdout-end')))
  }

  function settle(id: string) {
    if (busy) return
    const launchedFrom = route.current
    evaluate.mutate(id, {
      onSuccess: completed => { if (route.current === launchedFrom) select(id, completed.id) },
    })
  }

  const error = seal.error ?? evaluate.error
  return <section className="space-y-2" aria-label="冻结留出验证">
    <form className="flex flex-wrap items-end gap-3" onSubmit={submit}>
      <label className="grid gap-1 text-xs text-secondary">留出期起日<input className={field} name="holdout-start" type="date" required /></label>
      <label className="grid gap-1 text-xs text-secondary">留出期止日<input className={field} name="holdout-end" type="date" required /></label>
      <button type="submit" className={button} disabled={busy}>{seal.isPending ? '冻结中…' : '冻结未来留出期'}</button>
    </form>
    {error && <p role="alert" className="text-sm text-danger">{message(error)}</p>}
    {plans.error && <p role="alert" className="text-sm text-danger">
      {message(plans.error)} <button type="button" className={button} onClick={() => void plans.refetch()}>重试读取计划</button>
    </p>}
    {plans.isPending && <p role="status" className="text-sm text-secondary">读取冻结计划…</p>}
    {plans.data?.length === 0 && <p className="text-sm text-secondary">这个开发报告还没有冻结留出计划。</p>}
    {active && statusOf(active) === 'sealed' && <div className="flex flex-wrap items-center gap-2">
      <span className="text-sm text-secondary">已选 {active.start} 至 {active.end}</span>
      <button type="button" className={button} disabled={busy} onClick={() => settle(active.id)}>
        {evaluate.isPending ? '结算中…' : '按冻结计划结算留出期'}
      </button>
    </div>}
    {!!plans.data?.length && <ul className="space-y-1 text-sm" aria-label="已冻结留出计划">
      {plans.data.map(plan => {
        const status = statusOf(plan)
        const replacement = plan.superseded_by
        const selected = plan.id === active?.id
        return <li key={plan.id} className="flex flex-wrap items-center gap-2">
          <span className="text-secondary">{plan.start} 至 {plan.end} · {statusLabel[status]}</span>
          {status === 'completed' && <button type="button" className={button} disabled={busy}
            onClick={() => select(plan.id, plan.id)}>查看结算报告</button>}
          {status === 'sealed' && <button type="button" className={button} disabled={busy || selected}
            onClick={() => select(plan.id)}>{selected ? '已选用' : '选用冻结计划'}</button>}
          {status === 'superseded' && replacement && <button type="button" className={button} disabled={busy}
            onClick={() => select(replacement, plan.superseded_by_development_id ?? development)}>查看替代计划</button>}
          {status === 'stale' && plan.start > cnToday() && <button type="button" className={button} disabled={busy}
            onClick={() => freeze(plan.start, plan.end)}>用当前版本重新冻结</button>}
        </li>
      })}
    </ul>}
  </section>
}
