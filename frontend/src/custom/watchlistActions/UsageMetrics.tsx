import { useEffect, useState } from 'react'
import { button, panel } from './shared'
import { metricsChanged, readMetrics, setMetricsEnabled } from './usage'

export function UsageMetrics() {
  const [metrics, setMetrics] = useState(readMetrics)
  useEffect(() => {
    function refresh() { setMetrics(readMetrics()) }
    window.addEventListener(metricsChanged, refresh)
    return () => window.removeEventListener(metricsChanged, refresh)
  }, [])
  const previews = metrics.events.filter(row => row.kind === 'preview')
  const ready = previews.filter(row => row.ready)
  const times = ready.map(row => row.elapsedMs).sort((a, b) => a - b)
  const reviewed = metrics.events.filter(row => row.kind === 'review').length
  const blocked = new Map<string, number>()
  for (const row of previews) if (!row.ready) blocked.set(row.category, (blocked.get(row.category) ?? 0) + 1)
  return <details className={panel}>
    <summary className="cursor-pointer font-medium text-foreground">本机试用统计</summary>
    <div className="mt-3 space-y-2 text-sm text-secondary">
      <p>仅在此浏览器保存最近 100 条预览耗时、失败类别和复盘周记录。关闭时清空。</p>
      <button type="button" className={button} onClick={() => setMetricsEnabled(!metrics.enabled)}>
        {metrics.enabled ? '关闭并清空' : '开启本机统计'}
      </button>
      {metrics.enabled && <p>预览成功 {ready.length} / {previews.length} · 成功预览耗时中位数 {times.length ? `${(times[Math.floor((times.length - 1) / 2)] / 1000).toFixed(1)} 秒` : '—'} · 有效复盘 {reviewed} 周</p>}
      {metrics.enabled && blocked.size > 0 && <ul>{[...blocked].map(([name, count]) => <li key={name}>{name} · {count}</li>)}</ul>}
    </div>
  </details>
}
