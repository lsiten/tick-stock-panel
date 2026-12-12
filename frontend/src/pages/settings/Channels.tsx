import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Check, ChevronRight, MessageCircle, Save, Unplug, X } from 'lucide-react'
import { api, type AssistantChannel } from '@/lib/api'
import { toast } from '@/components/Toast'
import { QK } from '@/lib/queryKeys'

const PLATFORM_ORDER = ['feishu', 'slack', 'dingtalk', 'wecom', 'telegram']
const FIELD_LABELS: Record<string, string> = {
  app_id: 'App ID', app_secret: 'App Secret', bot_token: 'Bot Token',
  app_token: 'App Token', signing_secret: 'Signing Secret',
  app_key: 'AppKey', bot_id: 'BotID', secret: 'Secret',
}

const icons: Record<string, string> = {
  feishu: '飞', slack: '✣', dingtalk: '钉', wecom: '企', telegram: '➤',
}

export function SettingsChannelsPanel({ embeddedFeishu = false }: { embeddedFeishu?: boolean; highlight?: string } = {}) {
  const qc = useQueryClient()
  const channels = useQuery({ queryKey: QK.assistantChannels, queryFn: api.assistantChannels })
  const [editing, setEditing] = useState<AssistantChannel | null>(null)
  const [values, setValues] = useState<Record<string, string>>({})
  const [feishuQr, setFeishuQr] = useState<Awaited<ReturnType<typeof api.assistantFeishuQr>> | null>(null)

  useEffect(() => {
    if (!feishuQr || feishuQr.status !== 'pending') return
    let cancelled = false
    const interval = window.setInterval(async () => {
      try {
        const next = await api.assistantFeishuQrStatus(feishuQr.session_id)
        if (cancelled) return
        setFeishuQr(next)
        if (next.status === 'connected') {
          toast('飞书 Bot 已连接', 'success')
          qc.invalidateQueries({ queryKey: QK.assistantChannels })
          qc.invalidateQueries({ queryKey: QK.forecasts })
          setValues(prev => ({ ...prev, app_id: next.app_id }))
        } else if (next.status === 'error' || next.status === 'expired') {
          toast(next.error || '飞书扫码授权失败', 'error')
        }
      } catch {
        // A temporary network failure should not cancel an active scan.
      }
    }, Math.max(2000, feishuQr.poll_interval_seconds * 1000))
    return () => {
      cancelled = true
      window.clearInterval(interval)
    }
  }, [feishuQr, qc])
  const save = useMutation({
    mutationFn: ({ platform, values }: { platform: string; values: Record<string, string> }) => api.saveAssistantChannel(platform, values),
    onSuccess: async (row) => {
      const probe = await api.probeAssistantChannel(row.platform)
      if (!probe.ok) toast(probe.detail, 'error')
      else toast(`${row.label} 凭据验证通过`, 'success')
      qc.invalidateQueries({ queryKey: QK.assistantChannels })
      qc.invalidateQueries({ queryKey: QK.forecasts })
      setEditing(null)
    },
  })
  const disconnect = useMutation({
    mutationFn: api.disconnectAssistantChannel,
    onSuccess: async () => {
      await Promise.all([
        qc.invalidateQueries({ queryKey: QK.assistantChannels }),
        qc.invalidateQueries({ queryKey: QK.forecasts }),
      ])
    },
  })
  const rows = useMemo(() => {
    const source = channels.data ?? []
    const order = embeddedFeishu ? ['feishu'] : PLATFORM_ORDER
    return order.map(platform => source.find(row => row.platform === platform)).filter(Boolean) as AssistantChannel[]
  }, [channels.data, embeddedFeishu])

  const open = useCallback((row: AssistantChannel) => {
    const next: Record<string, string> = {}
    for (const field of row.fields) {
      // Secret fields are intentionally blank: an empty value means keep the
      // encrypted value already stored on the server.
      next[field] = row.config[field] && !row.config[field].includes('•') ? row.config[field] : ''
    }
    setValues(next); setFeishuQr(null); setEditing(row)
  }, [])
  const openedFeishu = useRef(false)
  useEffect(() => {
    const row = rows[0]
    if (embeddedFeishu && !openedFeishu.current && row) {
      openedFeishu.current = true
      open(row)
    }
  }, [embeddedFeishu, open, rows])

  return <div className="max-w-4xl space-y-6">
    {!embeddedFeishu && <div className="flex items-center justify-between gap-4">
      <div>
        <h2 className="text-lg font-semibold text-foreground">消息渠道</h2>
        <p className="mt-1 text-xs text-secondary">把本地 AI 助手接入团队已有的聊天工具。</p>
      </div>
      <div className="rounded-full border border-border bg-surface px-3 py-1.5 text-xs text-secondary">⌂ lsiten 工作区</div>
    </div>}
    <div className="overflow-hidden rounded-xl border border-border bg-surface/40">
      {rows.map((row, index) => <div key={row.platform} className={`flex min-h-24 items-center gap-4 px-5 py-4 ${index ? 'border-t border-border' : ''}`}>
        <div className="flex h-10 w-10 shrink-0 items-center justify-center rounded-xl bg-elevated text-sm font-semibold text-foreground">{icons[row.platform] ?? <MessageCircle className="h-5 w-5" />}</div>
        <div className="min-w-0 flex-1">
          <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
            <span className="text-base font-medium text-foreground">{row.label}</span>
            {row.agent_names.map(name => <span key={name} className="rounded-full bg-elevated px-2.5 py-1 text-xs text-secondary">● {name}</span>)}
          </div>
          <div className="mt-1 flex items-center gap-2 text-xs text-secondary">
            {row.connected ? <><Check className="h-3.5 w-3.5 text-emerald-500" />已连接</> : row.configured ? <><ChevronRight className="h-3.5 w-3.5 text-amber-500" />已配置，等待连接</> : <><Unplug className="h-3.5 w-3.5" />已断开</>}
            <span className="text-muted">{row.description}</span>
          </div>
        </div>
        <button onClick={() => open(row)} className="inline-flex min-h-9 items-center gap-1.5 rounded-lg border border-border px-3 py-2 text-sm text-foreground hover:bg-elevated">
          {row.configured ? '管理' : '连接'} <ChevronRight className="h-4 w-4" />
        </button>
      </div>)}
      {!rows.length && <div className="p-6 text-center text-sm text-secondary">
        {channels.isError ? <button type="button" onClick={() => void channels.refetch()}>获取渠道失败，重试</button> : '加载中…'}
      </div>}
    </div>
    {editing && <div className="rounded-xl border border-border bg-surface p-5 shadow-lg">
      <div className="flex items-center justify-between">
        <div><h3 className="font-medium text-foreground">连接 {editing.label}</h3><p className="mt-1 text-xs text-secondary">凭据只保存在本机，不会回显完整密钥。</p></div>
        <button onClick={() => setEditing(null)} className="rounded p-1 text-muted hover:bg-elevated hover:text-foreground"><X className="h-4 w-4" /></button>
      </div>
      {editing.platform === 'feishu' && <div className="mt-4 rounded-lg border border-accent/30 bg-accent/5 p-3">
        <div className="flex items-center justify-between gap-3">
          <div><p className="text-sm font-medium text-foreground">飞书 App 扫码授权</p><p className="mt-1 text-xs text-secondary">{embeddedFeishu ? '无需预先填写 App ID。申请后打开飞书官方授权页。' : '无需预先填写 App ID。点击后生成一次性二维码，用飞书 App 扫码并授权创建 Bot。'}</p></div>
          <button onClick={async () => { try { setFeishuQr(await api.assistantFeishuQr()) } catch (error) { toast(error instanceof Error ? error.message : '飞书二维码申请失败', 'error') } }} className="shrink-0 rounded-lg border border-accent/40 px-3 py-2 text-xs text-accent hover:bg-accent/10">{embeddedFeishu ? '申请授权' : '生成二维码'}</button>
        </div>
        {feishuQr && <div className="mt-3 flex flex-col items-center gap-2 rounded-lg bg-white p-3">{!embeddedFeishu && <img className="h-48 w-48" alt="飞书扫码授权二维码" src={`https://api.qrserver.com/v1/create-qr-code/?size=240x240&data=${encodeURIComponent(feishuQr.qr_code_url)}`} />}<p className="text-xs text-secondary">{feishuQr.status === 'pending' ? '请在飞书完成授权，授权后会自动连接。' : feishuQr.status === 'connected' ? '授权完成，Bot 已连接。' : feishuQr.error || '二维码已失效，请重新生成。'}</p><a className="max-w-full break-all text-[10px] text-secondary underline" href={feishuQr.qr_code_url} target="_blank" rel="noreferrer">{embeddedFeishu ? '打开飞书授权页' : '无法扫码时打开飞书授权链接'}</a></div>}
      </div>}
      <div className="mt-4 grid gap-3 sm:grid-cols-2">
        {editing.fields.map(field => <label key={field} className="space-y-1.5 text-xs text-secondary">
          <span>{FIELD_LABELS[field] ?? field}</span>
          <input type="password" value={values[field] ?? ''} onChange={e => setValues(prev => ({ ...prev, [field]: e.target.value }))} placeholder={editing.config[field] ? '已保存，留空保持不变' : `请输入 ${FIELD_LABELS[field] ?? field}`} className="w-full rounded-lg border border-border bg-base px-3 py-2 text-sm text-foreground outline-none focus:border-accent" />
        </label>)}
      </div>
      <div className="mt-5 flex items-center gap-2">
        <button disabled={save.isPending} onClick={() => save.mutate({ platform: editing.platform, values })} className="inline-flex items-center gap-2 rounded-lg bg-accent px-4 py-2 text-sm font-medium text-white disabled:opacity-50"><Save className="h-4 w-4" />{save.isPending ? '连接中…' : '保存并连接'}</button>
        {editing.configured && <button disabled={disconnect.isPending} onClick={() => { disconnect.mutate(editing.platform); setEditing(null) }} className="inline-flex items-center gap-2 rounded-lg border border-danger/40 px-4 py-2 text-sm text-danger hover:bg-danger/10"><Unplug className="h-4 w-4" />断开</button>}
      </div>
    </div>}
  </div>
}
