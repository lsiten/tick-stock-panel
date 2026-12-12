type Event =
  | { kind: 'preview'; ready: boolean; elapsedMs: number; category: string }
  | { kind: 'review'; week: string }

const key = 'tsp-watchlist-workflow-v1'

interface Metrics {
  enabled: boolean
  events: Event[]
}

export function readMetrics(): Metrics {
  try {
    const contents = localStorage.getItem(key)
    if (contents) return JSON.parse(contents)
  } catch {
    // Unavailable browser storage leaves optional metrics disabled.
  }
  return { enabled: false, events: [] }
}

function save(value: Metrics) {
  try { localStorage.setItem(key, JSON.stringify(value)) } catch {
    // Some private profiles disable persistent storage.
  }
  window.dispatchEvent(new CustomEvent(key))
}

export function setMetricsEnabled(enabled: boolean) {
  save({ enabled, events: enabled ? readMetrics().events : [] })
}

export function recordMetric(event: Event) {
  const metrics = readMetrics()
  if (!metrics.enabled) return
  if (event.kind === 'review' && metrics.events.some(row => row.kind === 'review' && row.week === event.week)) return
  save({ ...metrics, events: [...metrics.events, event].slice(-100) })
}

export const metricsChanged = key
