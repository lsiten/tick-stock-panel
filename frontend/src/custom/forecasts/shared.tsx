import { openStockPreview } from '@/extensions/stockPreview'
import type { ForecastDirection, ForecastModel, ForecastPrediction } from '@/lib/forecastTypes'

export const primaryButton = 'inline-flex min-h-11 items-center justify-center gap-1.5 rounded-lg bg-accent px-3 text-xs font-semibold text-white hover:bg-accent/85 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent focus-visible:ring-offset-2 focus-visible:ring-offset-base disabled:opacity-50 md:min-h-9'
export const secondaryButton = 'inline-flex min-h-11 items-center justify-center gap-1.5 rounded-lg border border-border bg-surface px-3 text-xs font-medium text-foreground hover:bg-base focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent disabled:opacity-50 md:min-h-9'
export const field = 'min-h-11 rounded-lg border border-border bg-base px-3 text-sm text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent md:min-h-9'
export const surface = 'rounded-xl border border-border bg-surface'
export const directionLabel: Record<ForecastDirection, string> = { up: '上涨', flat: '震荡', down: '下跌' }
export const modelLabel: Record<ForecastModel, string> = { ma20: '20 日均线', ma5: '5 日均线', base_rate: '历史频率' }
const directionColor: Record<ForecastDirection, { text: string; fill: string }> = {
  up: { text: 'text-foreground', fill: 'bg-bull' },
  flat: { text: 'text-secondary', fill: 'bg-muted' },
  down: { text: 'text-foreground', fill: 'bg-bear' },
}
const displayDirections: readonly ForecastDirection[] = ['up', 'flat', 'down']

export function Direction({ value }: { value: ForecastDirection }) {
  return <span className={directionColor[value].text}>{directionLabel[value]}</span>
}

export function StockName({ symbol, name }: { symbol: string; name?: string }) {
  return (
    <button
      type="button"
      className="text-left leading-5 hover:text-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent"
      onClick={() => openStockPreview({ symbol, name })}
    >
      {name && <span className="block text-sm font-semibold">{name}</span>}
      <span className="block font-mono text-xs text-secondary">{symbol}</span>
    </button>
  )
}

export function Probability({ prediction }: { prediction: ForecastPrediction }) {
  const model = prediction.forecasts[prediction.model]
  return (
    <div className="min-w-0">
      <div className="flex h-1.5 overflow-hidden rounded-full bg-base" aria-hidden="true">
        {displayDirections.map(item => (
          <span key={item} className={directionColor[item].fill} style={{ width: `${model[item] * 100}%` }} />
        ))}
      </div>
      <div className="mt-2 flex flex-wrap justify-between gap-x-3 gap-y-1 text-xs tabular-nums">
        {displayDirections.map(item => (
          <span key={item} className={directionColor[item].text}>{directionLabel[item]} {(model[item] * 100).toFixed(1)}%</span>
        ))}
      </div>
    </div>
  )
}

export function beijingTime(iso?: string | null) {
  if (!iso) return '—'
  return new Intl.DateTimeFormat('zh-CN', {
    timeZone: 'Asia/Shanghai', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit',
  }).format(new Date(iso))
}

export function errorMessage(error: unknown) {
  return error instanceof Error ? error.message : '请求失败，请重试'
}
