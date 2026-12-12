import { lazy } from 'react'
import { BookOpen } from 'lucide-react'
import type { FrontendExtension } from '@/extensions/types'

const Wiki = lazy(() => import('./Page').then(module => ({ default: module.StrategyWikiPage })))

const extension: FrontendExtension = {
  id: 'local.strategy-wiki',
  apiVersion: 1,
  routes: [{ id: 'strategy-wiki', path: '/strategy-wiki', component: Wiki }],
  navigation: [{ id: 'strategy-wiki', routeId: 'strategy-wiki', label: '策略 Wiki', icon: BookOpen }],
}

export default extension
