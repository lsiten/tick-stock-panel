export const panel = 'min-w-0 rounded-xl border border-border bg-surface/40 p-4 sm:p-5'
export const field = 'min-h-11 w-full min-w-0 rounded-lg border border-border bg-surface px-3 text-sm text-foreground focus-visible:ring-2 focus-visible:ring-accent'
export const label = 'grid min-w-0 content-start gap-1.5 text-sm text-secondary'
const buttonBase = 'inline-flex min-h-11 items-center justify-center rounded-lg border border-border px-3 text-sm font-medium text-foreground focus-visible:ring-2 focus-visible:ring-accent disabled:opacity-50'
export const button = `${buttonBase} bg-surface hover:bg-accent/10`
export const primary = `${buttonBase} bg-accent/20 hover:bg-accent/30`

export function Failure({ error, retry }: { readonly error: unknown; readonly retry?: () => void }) {
  const message = error instanceof Error ? error.message : '请求未完成'
  return <div role="alert" className="flex flex-wrap items-center gap-2 break-words text-sm text-danger">
    <span>{message}</span>
    {retry && <button className={button} type="button" onClick={retry}>重试</button>}
  </div>
}

export function utcDate(value: string) {
  return new Date(value).toLocaleString('zh-CN', { timeZone: 'Asia/Shanghai', hour12: false })
}
