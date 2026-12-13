import { lazy, type ComponentType } from 'react'

const lazyPage = (load: () => Promise<any>, name: string) =>
  lazy(() => load().then((m) => ({ default: m[name] }))) as ComponentType

const OverviewPage = lazyPage(() => import('./pages-workspace'), 'OverviewPage')
const ChatPage = lazyPage(() => import('./pages-workspace'), 'ChatPage')
const HistoryPage = lazyPage(() => import('./pages-workspace'), 'HistoryPage')
const ReportPage = lazyPage(() => import('./pages-workspace'), 'ReportPage')
const ModelsPage = lazyPage(() => import('./pages-ai'), 'ModelsPage')
const FmbotPage = lazyPage(() => import('./pages-fmbot'), 'FmbotPage')
const BrainPage = lazyPage(() => import('./pages-sections'), 'BrainPage')
const GroupsHubPage = lazyPage(() => import('./pages-sections'), 'GroupsHubPage')
const TypingHubPage = lazyPage(() => import('./pages-sections'), 'TypingHubPage')
const ExplorePage = lazyPage(() => import('./pages-sections'), 'ExplorePage')
const ChannelsPage = lazyPage(() => import('./pages-sections'), 'ChannelsPage')
const SysOpsPage = lazyPage(() => import('./pages-sections'), 'SysOpsPage')

export const PAGES: Record<string, ComponentType> = {
  overview: OverviewPage,
  chat: ChatPage,
  history: HistoryPage,
  report: ReportPage,
  skills: FmbotPage,
  fmbot: FmbotPage,
  models: ModelsPage,
  brain: BrainPage,
  humanlike: BrainPage,
  memory: BrainPage,
  groups_hub: GroupsHubPage,
  groups: GroupsHubPage,
  members: GroupsHubPage,
  behavior: GroupsHubPage,
  typing_hub: TypingHubPage,
  library: TypingHubPage,
  typing: TypingHubPage,
  explore: ExplorePage,
  bili: ExplorePage,
  douyin: ExplorePage,
  world: ExplorePage,
  channels: ChannelsPage,
  qq: ChannelsPage,
  plugins: ChannelsPage,
  sys_ops: SysOpsPage,
  ops: SysOpsPage,
  proxy: SysOpsPage,
  config: SysOpsPage,
  security: SysOpsPage,
}
