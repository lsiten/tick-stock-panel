export interface HoldingFill {
  day: string
  side: 'sell' | 'buy'
  qty: number
  price: number
}

export interface HoldingLeg {
  symbol: string
  qty: number
  cost_price: number
  buy_date: string | null
  step: number
  style: 'close' | 'swing'
  fills: HoldingFill[]
}

export interface HoldingPlan {
  enabled: boolean
  wecom: boolean
  baseline_date: string
  baseline_value: number
  risk_budget: number
  cash: number
  fee_bps: number
  target_pct: number
  sector_etfs: string[]
  positions: HoldingLeg[]
}

export interface HoldingDecision {
  symbol: string
  valid_for_ms?: number
  shares: number
  sold: number
  avg_sale: number | null
  price: number | null
  at: string | null
  vwap: number | null
  action: 'hold' | 'near' | 'watch' | 'warning' | 'risk' | 'recovered' | 'reduce' | 'restore' | 'unavailable'
  suggested: number
  reason: string
  support?: number
  atr?: number
  ma10_cross?: number
  ma20_cross?: number
  watch_price?: number | null
  sale_limit?: number | null
  net_spread?: number | null
  volume_ratio?: number | null
  next_support?: number
  next_watch?: number | null
  next_ma20?: number
  next_ma10?: number
}

export interface HoldingReport {
  day: string
  final: boolean
  source: string
  market: string
  market_ok: boolean | null
  value: number | null
  gap: number | null
  drawdown: number | null
  risk_stage: number | null
  cash_left: number
  rows: HoldingDecision[]
  annual?: Record<string, { days: number; expected: number; broken: number; recovered: number; drawdown: number }>
}

export interface HoldingStatus {
  revision: string
  plan: HoldingPlan | null
  eligible: HoldingLeg[]
  channel: string
  realtime: boolean
  feed?: {
    state: 'disabled' | 'offline' | 'paused' | 'closed' | 'waiting' | 'live' | 'partial' | 'stale'
    valid_for_ms: number | null
  }
  report: HoldingReport | null
  issue: string
  delivery: { at: string; status: 'accepted' | 'unconfirmed' | 'blocked' } | null
}
