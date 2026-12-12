import type { ActionArm } from '@/lib/watchlistActionTypes'

export const arms = [
  ['rules', '日线规则'],
  ['forecast', '日线规则 + 预测'],
  ['benchmark', '等权持有'],
] as const satisfies readonly (readonly [ActionArm, string])[]

export const panel = 'rounded-xl border border-border bg-surface/40 p-4 sm:p-5'
export const button = 'inline-flex min-h-11 items-center justify-center rounded-lg border border-border bg-surface px-3 text-sm text-secondary hover:text-foreground focus-visible:ring-2 focus-visible:ring-accent disabled:opacity-55'
export const primaryButton = 'inline-flex min-h-11 items-center justify-center rounded-lg border border-accent/40 bg-accent/15 px-3 text-sm font-semibold text-foreground hover:bg-accent/25 focus-visible:ring-2 focus-visible:ring-accent disabled:opacity-55'
export const field = 'min-h-11 min-w-0 rounded-lg border border-border bg-surface px-3 text-foreground focus-visible:ring-2 focus-visible:ring-accent'

export function message(error: unknown) {
  return error instanceof Error ? error.message : '请求失败，请重试'
}

export function pct(value: number | null) {
  return value == null ? '—' : `${value > 0 ? '+' : ''}${value.toFixed(2)}%`
}

export function money(value: number) {
  return value.toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })
}
