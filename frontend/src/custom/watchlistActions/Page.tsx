import { useState } from 'react'
import { keepPreviousData, useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { useSearchParams } from 'react-router-dom'
import { PageHeader } from '@/components/PageHeader'
import { api } from '@/lib/api'
import { QK } from '@/lib/queryKeys'
import type { ActionArm } from '@/lib/watchlistActionTypes'
import { Decisions, Review } from './Results'
import { Setup } from './Setup'
import { Attribution, Research } from './Research'
import { Reminder } from './Reminder'
import { UsageMetrics } from './UsageMetrics'
import { arms, button, field, message, panel, primaryButton } from './shared'

export function ActionsPage() {
  const [search, setSearch] = useSearchParams()
  const day = search.get('day') ?? ''
  const study = search.get('study') ?? ''
  const [arm, setArm] = useState<ActionArm>('rules')
  const qc = useQueryClient()
  const query = useQuery({
    queryKey: [...QK.watchlistActions, study, day],
    queryFn: () => api.watchlistActions(day, study),
    refetchInterval: 30_000,
    placeholderData: keepPreviousData,
  })
  const generate = useMutation({
    mutationFn: api.generateWatchlistActions,
    onSuccess: async () => {
      setContext(study, '')
      await qc.invalidateQueries({ queryKey: QK.watchlistActions })
    },
  })
  const pause = useMutation({
    mutationFn: api.pauseWatchlistActions,
    onSuccess: async () => {
      generate.reset()
      await qc.invalidateQueries({ queryKey: QK.watchlistActions })
    },
  })
  const archive = useMutation({
    mutationFn: api.archiveWatchlistActions,
    onSuccess: async () => {
      setContext('', '')
      await qc.invalidateQueries({ queryKey: QK.watchlistActions })
    },
  })
  function setContext(key: string, date: string) {
    setSearch(current => {
      const next = new URLSearchParams(current)
      for (const [name, value] of [['study', key], ['day', date]]) {
        if (value) next.set(name, value)
        else next.delete(name)
      }
      return next
    }, { replace: true })
  }
  const data = query.data
  const archived = !!data?.study?.archived_at
  const busy = generate.isPending || pause.isPending || archive.isPending
  const error = generate.error ?? pause.error ?? archive.error

  return <div className="min-h-full">
    <PageHeader className="pl-14 md:pl-5" title="自选操作清单" subtitle="按自选分组生成交易计划，并用模拟成交复盘" />
    <div className="mx-auto max-w-6xl space-y-4 p-3 sm:p-6">
      {!data && query.isPending && <p role="status" className="p-3 text-sm text-secondary">正在读取操作清单…</p>}
      {query.isError && <div role="alert" className="flex flex-wrap items-center gap-3 text-sm text-danger">
        {message(query.error)} <button type="button" className={button} onClick={() => void query.refetch()}>重试</button>
      </div>}
      {!!data?.archives?.length && <label className="flex flex-wrap items-center gap-2 text-sm text-secondary">
        实验版本
        <select className={field} value={study} onChange={event => setContext(event.target.value, '')}>
          <option value="">当前实验</option>
          {data.archives.map(entry => <option key={entry.id} value={entry.id}>{entry.started_at.slice(0, 10)} · {entry.id.slice(0, 6)} · 已归档</option>)}
        </select>
      </label>}
      {data && !data.study && <Setup preferredGroup={search.get('group')} />}
      {data?.study && <>
        <section className={`${panel} space-y-3`} aria-label="模拟运行">
          <div className="flex flex-wrap items-center justify-between gap-3">
            <div>
              <p className="font-semibold">{archived ? '归档实验' : data.study.paused ? '模拟对照已暂停' : '模拟对照已启用'}</p>
              <p className="text-sm text-secondary">每组本金 ¥{data.study.config.capital.toLocaleString('zh-CN')} · 策略最多 {data.study.config.max_positions} 只 · 目标仓位上限 {Math.round(data.study.config.exposure_pct * 100)}%</p>
            </div>
            {!archived && <div className="flex flex-wrap gap-2">
              <button type="button" className={primaryButton}
                disabled={busy || data.study.paused} onClick={() => { pause.reset(); generate.mutate() }}>
                {generate.isPending ? '生成中…' : '生成下一份清单'}
              </button>
              <button type="button" className={button} disabled={busy}
                onClick={() => { generate.reset(); pause.mutate(!data.study?.paused) }}>
                {pause.isPending ? '正在更新…' : data.study.paused ? '恢复生成' : '暂停生成'}
              </button>
              {data.study.paused && <button type="button" className={button} disabled={busy}
                onClick={() => { if (window.confirm('归档当前实验并保留历史？归档后可启动新实验。')) archive.mutate() }}>
                归档实验
              </button>}
            </div>}
          </div>
          {!archived && data.study.paused && <p className="text-sm text-secondary">已提交的模拟委托仍按原窗口结算。</p>}
          {!archived && !data.study.paused && <div className="space-y-1 text-sm text-secondary">
            <p>{data.last_attempt ? `上次运行 ${new Date(data.last_attempt.at).toLocaleString('zh-CN')} · ${data.last_attempt.message}` : '尚未生成首份清单'}</p>
            <p>{data.next_run ? `下次调度 ${new Date(data.next_run).toLocaleString('zh-CN')}` : '自动调度当前不可用，可手动生成'}</p>
          </div>}
          {error && <p role="alert" className="text-sm text-danger">{message(error)}</p>}
          {generate.isSuccess && <p role="status" className="text-sm text-secondary">已读取 {generate.data.execution_date} 的存档清单。</p>}
          {data.issues.length > 0 && <ul role="alert" className="space-y-1 text-sm text-danger">
            {data.issues.map(issue => <li key={issue}>{issue}</li>)}
          </ul>}
          {data.plan ? <div className="flex flex-wrap items-end gap-3">
            <label className="grid gap-1 text-xs text-secondary">执行日期
              <select className={field} value={day} onChange={event => setContext(study, event.target.value)}>
                <option value="">最新清单</option>
                {data.dates.map(date => <option key={date} value={date}>{date}</option>)}
              </select>
            </label>
            <label className="grid gap-1 text-xs text-secondary">对照组
              <select className={field} value={arm} onChange={event => {
                const selected = arms.find(([key]) => key === event.target.value)
                if (selected) setArm(selected[0])
              }}>
                {arms.map(([key, label]) => <option key={key} value={key}>{label}</option>)}
              </select>
            </label>
          </div> : <p className="text-sm text-secondary">等待盘后行情和交易日历就绪，可手动生成首份清单。</p>}
        </section>
        {query.isPlaceholderData
          ? <p role="status" className="p-3 text-sm text-secondary">正在读取所选日期的清单…</p>
          : <Decisions plan={data.plan} names={data.names} outcomes={data.outcomes} arm={arm} />}
        <Review data={data} />
        <Attribution arm={arm} study={study} through={data.summary?.through} />
        {!archived && data.reminder && <Reminder enabled={data.reminder.enabled} origin={data.reminder.origin} />}
        <Research config={archived ? null : data.study.config} />
      </>}
      {data && <UsageMetrics />}
    </div>
  </div>
}
