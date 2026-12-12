import type { FormEvent } from 'react'
import { useMutation, useQueryClient } from '@tanstack/react-query'
import { api } from '@/lib/api'
import { QK } from '@/lib/queryKeys'
import { button, field, message, panel } from './shared'

export function Reminder({ enabled, origin }: { enabled: boolean; origin: string | null }) {
  const qc = useQueryClient()
  const save = useMutation({
    mutationFn: api.updateWatchlistReminder,
    onSuccess: () => qc.invalidateQueries({ queryKey: QK.watchlistActions }),
  })
  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const address = String(new FormData(event.currentTarget).get('origin'))
    save.mutate({ enabled: !enabled, ...(!enabled && { origin: address }) })
  }
  return <details className={panel}>
    <summary className="cursor-pointer font-medium text-foreground">飞书私聊提醒 · {enabled ? '已开启' : '关闭'}</summary>
    <form onSubmit={submit} className="mt-3 space-y-3">
      <p className="text-sm text-secondary">向已确认的飞书私聊发送变化后的操作和上次未成交原因。</p>
      {!enabled && <label className="grid gap-1 text-sm text-secondary">接收端可访问的工作台地址
        <input type="url" name="origin" defaultValue={origin ?? window.location.origin} required className={field} />
      </label>}
      <button type="submit" className={button} disabled={save.isPending}>
        {save.isPending ? '正在保存…' : enabled ? '关闭提醒' : '确认开启飞书提醒'}
      </button>
      {save.isError && <p role="alert" className="text-sm text-danger">{message(save.error)}</p>}
    </form>
  </details>
}
