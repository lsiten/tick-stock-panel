import { lazy } from 'react'
import { ClipboardList } from 'lucide-react'
import { Link } from 'react-router-dom'
import type { FrontendExtension, FrontendSlotContextMap } from '@/extensions/types'

const ActionsPage = lazy(() => import('./Page').then(module => ({ default: module.ActionsPage })))

function ActionLink({ selectedGroup }: FrontendSlotContextMap['watchlist.toolbar']) {
  const query = new URLSearchParams({ group: selectedGroup })
  return <Link to={`/watchlist-actions?${query}`}
    className="inline-flex min-h-8 items-center gap-1.5 rounded-lg border border-border bg-surface px-2.5 text-xs text-secondary hover:text-foreground focus-visible:ring-2 focus-visible:ring-accent">
    <ClipboardList size={14} aria-hidden="true" /> 操作清单
  </Link>
}

const extension: FrontendExtension = {
  id: 'local.watchlist-actions',
  apiVersion: 1,
  routes: [{ id: 'watchlist-actions', path: '/watchlist-actions', component: ActionsPage }],
  navigation: [{ id: 'watchlist-actions', routeId: 'watchlist-actions', label: '操作清单', icon: ClipboardList }],
  slots: [{ name: 'watchlist.toolbar', id: 'watchlist-actions-link', component: ActionLink }],
}

export default extension
