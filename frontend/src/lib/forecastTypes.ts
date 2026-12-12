export type ForecastDirection = 'up' | 'flat' | 'down'
export type ForecastModel = 'ma20' | 'ma5' | 'base_rate'

export interface ForecastSettings {
  readonly enabled: boolean
  readonly notify_feishu: boolean
  readonly symbols: readonly string[]
}

export interface ForecastPrediction {
  readonly direction: ForecastDirection
  readonly model: ForecastModel
  readonly sample_size: number
  readonly evaluated_sessions: number
  readonly forecasts: Readonly<Record<ForecastModel, Readonly<Record<ForecastDirection, number>>>>
}

export interface ForecastActual {
  readonly direction: ForecastDirection
  readonly return_pct: number
  readonly open: number
  readonly high: number
  readonly low: number
  readonly close: number
}

export interface ForecastRecord {
  readonly forecast: {
    readonly date: string
    readonly created_at: string
    readonly data_through: string
    readonly stocks: Readonly<Record<string, ForecastPrediction>>
    readonly skipped: Readonly<Record<string, string>>
    readonly research?: Readonly<Record<string, {
      readonly report_id: string
      readonly through: string
      readonly blockers: readonly string[]
      readonly shadow?: string | null
    }>>
    readonly advice?: Readonly<Record<string, {
      readonly rule_version: number
      readonly holding: string
      readonly without_position: string
      readonly reassess: string
    }>>
  }
  readonly actuals: Readonly<Record<string, ForecastActual>>
}

export interface ForecastRun {
  readonly at: string
  readonly state: string
  readonly message: string
  readonly preview?: ForecastRecord['forecast']
}

export interface ForecastDashboard {
  readonly calendar_years?: Readonly<Record<string, readonly number[]>>
  readonly settings: ForecastSettings
  readonly feishu: 'unconfigured' | 'awaiting_chat' | 'ambiguous' | 'ready'
  readonly records: readonly ForecastRecord[]
  readonly history_total?: number
  readonly watchlist: readonly { readonly symbol: string; readonly name: string }[]
  readonly names: Readonly<Record<string, string>>
  readonly scheduled: Partial<Readonly<Record<'forecast' | 'settle', string | null>>>
  readonly last_run: Partial<Readonly<Record<'forecast' | 'settle', ForecastRun>>>
  readonly evaluation: Readonly<Record<string, {
    readonly samples: number
    readonly hits: number
    readonly model: ForecastModel | null
    readonly scores: Partial<Readonly<Record<ForecastModel, number>>>
  }>>
}
