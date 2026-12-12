import { request } from '@/lib/api'

type Scalar = number | string | boolean

export interface WikiSource {
  readonly id: string
  readonly title: string
  readonly url: string | null
  readonly created_at: string
}

export interface WikiEdit {
  readonly slug: string
  readonly title: string
  readonly body: string
  readonly scope: string
  readonly kind: 'concept' | 'setup' | 'review'
  readonly related: readonly string[]
  readonly citations: readonly { readonly source_id: string; readonly locator: string }[]
  readonly expected_revision: number
}

export interface WikiPage extends Omit<WikiEdit, 'expected_revision'> {
  readonly revision: number
  readonly updated_at: string
}

export interface PairInput {
  readonly symbol: string
  readonly strategy_id: string
  readonly asset_type: 'stock' | 'etf'
  readonly hypothesis: string
  readonly page_slug: string | null
}

export interface WikiPair extends PairInput {
  readonly id: string
  readonly created_at: string
}

export type Sample = 'development' | 'holdout'
export type Conclusion = 'observe' | 'supported' | 'rejected' | 'insufficient'

export interface WikiRun {
  readonly run_id: string
  readonly sample: Sample
  readonly baseline_run_id: string | null
  readonly created_at: string
  readonly comparison: {
    readonly comparable: boolean
    readonly reasons: readonly string[]
    readonly delta: Readonly<Record<string, number>>
  } | null
  readonly evidence: {
    readonly config: {
      readonly start: string
      readonly end: string
      readonly params: Readonly<Record<string, Scalar>> | null
      readonly price_basis: string
      readonly slippage_bps: number
      readonly max_exposure_pct: number
      readonly regime_filter: unknown
    }
    readonly strategy: { readonly sha256: string }
    readonly data: { readonly sha256: string }
    readonly lookahead: { readonly status: string }
    readonly execution_timing: { readonly status: string }
    readonly result_summary: Readonly<Record<string, number | null>>
  }
  readonly feedback: readonly {
    readonly id: string
    readonly conclusion: Conclusion
    readonly note: string
    readonly recorded_at: string
  }[]
}

interface RunForm {
  readonly pair: WikiPair
  readonly start: string
  readonly end: string
  readonly params: Record<string, Scalar>
  readonly strong: boolean
  readonly exposure: number
}

const base = '/api/strategy-wiki'

function post<T>(path: string, body: unknown, timeoutMs?: number): Promise<T> {
  return request<T>(path, { method: 'POST', body: JSON.stringify(body), timeoutMs, quiet: true })
}

export const wikiApi = {
  pages: (q: string) => request<WikiPage[]>(`${base}/pages?q=${encodeURIComponent(q)}`, { quiet: true }),
  history: (slug: string) => request<WikiPage[]>(`${base}/pages/${encodeURIComponent(slug)}/history`, { quiet: true }),
  sources: () => request<WikiSource[]>(`${base}/sources`, { quiet: true }),
  source: (id: string) => request<WikiSource & { readonly content: string }>(`${base}/sources/${encodeURIComponent(id)}`, { quiet: true }),
  addSource: (source: { title: string; url: string | null; content: string }) => post<WikiSource>(`${base}/sources`, source),
  propose: (sourceId: string, focus: string, pairId: string | null) =>
    post<WikiEdit[]>(`${base}/draft`, { source_id: sourceId, focus, pair_id: pairId }, 180_000),
  revise: (pages: unknown) => post<WikiPage[]>(`${base}/pages`, pages),
  import: (data: unknown) => post<WikiPage[]>(`${base}/import`, data),
  lint: () => request<Record<string, string[]>>(`${base}/lint`, { quiet: true }),
  events: () => request<readonly { readonly kind: string; readonly target: string; readonly happened_at: string }[]>(`${base}/events`, { quiet: true }),
  pairs: () => request<WikiPair[]>(`${base}/pairs`, { quiet: true }),
  createPair: (input: PairInput) => post<WikiPair>(`${base}/pairs`, input),
  runs: (id: string) => request<WikiRun[]>(`${base}/pairs/${encodeURIComponent(id)}/runs`, { quiet: true }),
  sealHoldout: (id: string, input: Pick<RunForm, 'start' | 'end' | 'params' | 'strong' | 'exposure'> & {
    reference_run_id?: string; data_sha256?: string
  }) =>
    post<{ id: string; effective_params?: RunForm['params'] | null; execution_config?: Record<string, unknown> | null }>(
      `${base}/pairs/${encodeURIComponent(id)}/holdout`, input,
    ),
  attach: (id: string, run: { run_id: string; sample: Sample; baseline_run_id: string | null; holdout_plan_id?: string | null }) =>
    post<WikiRun>(`${base}/pairs/${encodeURIComponent(id)}/runs`, run),
  researchRun: ({ pair, start, end, params, strong, exposure, execution }: RunForm & { execution?: Record<string, unknown> }) =>
    post<{ run_id: string | null; evidence?: { persistence?: { status: string } } }>(
      '/api/backtest/strategy/run',
      {
        ...execution,
        strategy_id: pair.strategy_id, symbols: [pair.symbol], asset_type: pair.asset_type, start, end, params,
        entry_fill: 'open_t+1', exit_fill: 'open_t+1', max_positions: 1, max_exposure_pct: exposure, price_basis: 'qfq',
        regime_filter: strong ? { states: ['strong', 'lean_strong'] } : null,
      },
      300_000,
    ),
  feedback: (id: string, run: string, input: { conclusion: Conclusion; note: string }) =>
    post(`${base}/pairs/${encodeURIComponent(id)}/runs/${encodeURIComponent(run)}/feedback`, input),
}
