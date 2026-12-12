import { lazy } from 'react'
import { Activity } from 'lucide-react'
import { Link } from 'react-router-dom'
import type { FrontendExtension } from '@/extensions/types'

const ForecastPage = lazy(() => import('./Page').then(module => ({ default: module.ForecastPage })))

function WatchlistForecastLink() {
  return (
    <Link to="/forecasts" className="inline-flex min-h-8 items-center gap-1.5 rounded-lg border border-border bg-surface px-2.5 text-xs text-secondary hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent">
      <Activity size={14} aria-hidden="true" />
      盘前预测
    </Link>
  )
}

const extension: FrontendExtension = {
  id: 'official.forecasts',
  apiVersion: 1,
  routes: [{ id: 'forecasts', path: '/forecasts', component: ForecastPage }],
  navigation: [{ id: 'forecasts', routeId: 'forecasts', label: '盘前预测', icon: Activity }],
  slots: [{ name: 'watchlist.toolbar', id: 'forecasts-link', component: WatchlistForecastLink }],
}

export default extension
