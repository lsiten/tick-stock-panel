export type ActionArm = 'benchmark' | 'rules' | 'forecast'
export type StockAction = 'buy' | 'reduce' | 'exit' | 'hold' | 'watch' | 'wait'

export interface ActionConfig {
  group_id: string
  capital: number
  max_positions: number
  exposure_pct: number
  max_gap_pct: number
  commission_pct: number
  stamp_tax_pct: number
  slippage_bps: number
}

export interface ActionStudy {
  id: string
  started_at: string
  config: ActionConfig
  paused: boolean
  archived_at?: string | null
}

export interface StockDecision {
  symbol: string
  action: StockAction
  reason: string
  held: number
  qty: number
  raw_close: number | null
  max_buy_price: number | null
  expected_weight: number | null
  momentum: number | null
  forecast_up: number | null
}

export interface ActionPlan {
  signal_date: string
  execution_date: string
  created_at: string
  group_name: string
  members: string[]
  benchmark_members: string[]
  decisions: Record<ActionArm, StockDecision[]>
}

export interface ActionOutcome {
  status: 'pending' | 'filled' | 'cancelled' | 'expired' | 'missing' | 'rejected'
  reason: string | null
  fill_price: number | null
  fees: number | null
}

export interface WeeklyMetrics {
  net_pct: number | null
  net_pnl: number
  nav: number
  max_drawdown_pct: number | null
  avg_exposure_pct: number | null
  fills: number
  unfilled: number
  fees: number
  requested: number
}

export interface ActionDashboard {
  study: ActionStudy | null
  dates: string[]
  plan: ActionPlan | null
  names: Record<string, string>
  outcomes: Record<string, ActionOutcome>
  accounts: Record<string, string>
  summary: {
    from_date: string
    through: string
    sessions: number
    arms: Record<ActionArm, {
      net_pct: number
      net_pnl: number
      max_drawdown_pct: number
      avg_exposure_pct: number | null
      fills: number
    }>
  } | null
  coverage: { incomplete_sessions: number; estimated_sessions: number; unverified_sessions: number } | null
  expected_sessions: { count: number; missing: number } | null
  weeks: Array<{ week: string; through: string; sessions: number; arms: Record<ActionArm, WeeklyMetrics> }>
  issues: string[]
  archives: ActionStudy[]
  last_attempt: { at: string; state: 'ready' | 'waiting' | 'failed'; message: string; next_execution: string | null } | null
  next_run: string | null
  reminder: { enabled: boolean; origin: string | null }
}

export interface ActionPreview {
  group_name: string
  symbols: string[]
  excluded: string[]
  missing: string[]
  message: string | null
  names: Record<string, string>
  plan: ActionPlan | null
}

export interface TradeAttributionResult {
  closed_orders: number
  rounds: Array<{ symbol: string; open_date: string; close_date: string; qty: number; pnl: number; entry_reason: string; exit_reason: string }>
  exit_pnl: Array<{ reason: string; pnl: number }>
  unfilled: Record<string, number>
}

export interface WatchlistReplayRequest {
  config: ActionConfig
  start: string
  end: string
  extra_slippage_bps: number
  min_closed_orders: number
  max_extra_drawdown_pct: number
  single_symbol?: string
  probability_margin?: number
}

export interface WatchlistHoldoutPlan {
  id: string
  development_id: string
  sealed_at: string
  request: WatchlistReplayRequest
  implementation_sha256: string
  readonly supersedes?: readonly string[]
}

export interface WatchlistHoldoutSummary {
  id: string
  start: string
  end: string
  completed: boolean
  readonly status?: 'sealed' | 'stale' | 'superseded' | 'completed'
  readonly superseded_by?: string | null
  readonly superseded_by_development_id?: string | null
}

export type ProbabilityGate = 'missing_forecast' | 'small_sample' | 'not_up' | 'below_margin' | 'allowed'
export type ReplayArm = ActionArm | 'matched'
export interface ReplayScenario {
  arms: Record<ReplayArm, ReplayArmResult> & Partial<Record<'probability' | 'entry_return' | 'entry_execution', ReplayArmResult>>
  filtered: Array<{ symbol: string; execution_date: string; status: string; reason: string | null; realized_pnl: number | null }>
  rules_entry_gates?: Partial<Record<ProbabilityGate, number>>
}

type ReplayArmResult = TradeAttributionResult & {
  net_pct: number; drawdown_pct: number; fills: number; estimated_sessions: number
  turnover_pct?: number | null; fill_rate?: number | null; closed_entries?: number
}

type EntryResearch = {
  readonly allowed_days: number
  readonly sessions: number
  readonly sample_ready_days?: number
  readonly last_sample_count?: number
  readonly blockers?: readonly string[]
}

export interface WatchlistReplayResult {
  id: string
  members: string[]
  sessions: number
  missing_market_sessions: number
  missing_symbol_sessions: number
  diagnostic_blockers: string[]
  factor_file_available: boolean
  request: WatchlistReplayRequest
  fingerprints: Record<string, string>
  normal: ReplayScenario
  stress: ReplayScenario | null
  mode?: 'current_members_diagnostic' | 'single_symbol_development' | 'sealed_holdout'
  candidate_blockers?: string[]
  readonly entry_return_research?: EntryResearch
  readonly entry_execution_research?: EntryResearch & {
    readonly excluded_labels: number
    readonly last_mean_pct: number | null
  }
  readonly market_coverage?: {
    readonly price_gaps: readonly string[]
    readonly signal_gaps: readonly string[]
    readonly confirmed_no_trade: readonly string[]
  }
  readonly forecast_input_checks?: Record<string, {
    readonly status: 'verified' | 'missing_legacy' | 'mismatch'
    readonly inputs_sha256: string | null
  }>
  forecast_diagnostics?: {
    warmup_settled: number
    gate_days: Partial<Record<ProbabilityGate, number>>
    model_days: Partial<Record<'ma20' | 'ma5' | 'base_rate', number>>
  }
  probability_evaluation?: {
    available: number; sessions: number; settled: number; entry_gate_days?: number
    readonly eligible_sessions?: number
    brier: number | null; base_rate_brier: number | null; brier_skill: number | null
    up_calibration: Array<{ lower_pct: number; samples: number; mean_up: number; observed_up: number }>
  }
  walk_forward?: Array<{
    train_end: string; test_start: string; test_end: string
    selected: { margin: number } | null
    test: Record<'rules' | 'probability', { net_pct: number; closed_orders: number }> | null
  }>
}
