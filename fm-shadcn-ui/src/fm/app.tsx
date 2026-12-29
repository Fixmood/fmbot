import { Component, Suspense, useCallback, useEffect, useRef, useState, type ErrorInfo, type ReactNode } from 'react'
import { Toaster, toast } from 'sonner'
import {
  Activity, Bell, BookOpen, Brain, Compass, Cpu, FileText, Globe, History, Inbox, LayoutDashboard, LogOut,
  Menu, MessagesSquare, Moon, PanelLeftClose, PanelLeftOpen, Puzzle, QrCode, ScrollText, Search, Settings, ShieldCheck, Sparkles,
  RefreshCw, SlidersHorizontal, Sun, Trophy, Tv, Undo2, UserRound, Users,
} from 'lucide-react'
import { Avatar, AvatarFallback, AvatarImage } from '@/components/ui/avatar'
import { Button } from '@/components/ui/button'
import {
  AlertDialog, AlertDialogAction, AlertDialogCancel, AlertDialogContent,
  AlertDialogDescription, AlertDialogFooter, AlertDialogHeader, AlertDialogTitle,
} from '@/components/ui/alert-dialog'
import {
  CommandDialog, CommandEmpty, CommandGroup, CommandInput, CommandItem, CommandList,
} from '@/components/ui/command'
import { Sheet, SheetContent, SheetDescription, SheetHeader, SheetTitle } from '@/components/ui/sheet'
import { cn } from '@/lib/utils'
import { fmDelete, fmGet, fmPost, qqAvatarUrl } from '@/lib/fm-api'
import { PAGES } from './pages'
import { UpdateChecker } from './update-check'

class PageErrorBoundary extends Component<
  { resetKey: string; onBack: () => void; children: ReactNode },
  { error: Error | null }
> {
  state: { error: Error | null } = { error: null }
  static getDerivedStateFromError(error: Error) { return { error } }
  componentDidCatch(error: Error, info: ErrorInfo) {
    console.error('[FM Studio] render error:', error, info.componentStack)
  }
  componentDidUpdate(prevProps: { resetKey: string }) {
    if (prevProps.resetKey !== this.props.resetKey && this.state.error) {
      this.setState({ error: null })
    }
  }
  render() {
    if (!this.state.error) return this.props.children
    return (
      <div className='mx-auto max-w-lg rounded-xl border border-destructive/30 bg-card p-6 text-sm shadow-xs'>
        <div className='font-semibold text-destructive'>当前页面渲染异常</div>
        <div className='mt-2 break-all rounded-md bg-muted px-3 py-2 font-mono text-xs text-muted-foreground'>
          {this.state.error.message || '未知前端异常'}
        </div>
        <div className='mt-4 flex gap-2'>
          <Button size='sm' onClick={() => window.location.reload()}>刷新页面</Button>
          <Button size='sm' variant='outline' onClick={() => { this.setState({ error: null }); this.props.onBack() }}>
            回到概览
          </Button>
        </div>
      </div>
    )
  }
}

/* ── 导航定义（12 项围绕 FM Bot 精简结构） ── */
export type NavItem = { key: string; title: string; icon: any }
export const NAV: { label: string; items: NavItem[] }[] = [
  { label: '工作台', items: [
    { key: 'overview', title: '概览', icon: LayoutDashboard },
    { key: 'chat', title: '实时聊天', icon: MessagesSquare },
    { key: 'history', title: '历史消息', icon: History },
    { key: 'report', title: '群日报', icon: FileText },
  ] },
  { label: 'Agent 大脑', items: [
    { key: 'skills', title: '技能与盯梢', icon: Sparkles },
    { key: 'models', title: '模型与额度', icon: Cpu },
    { key: 'brain', title: '拟人与记忆', icon: Brain },
  ] },
  { label: '群组与拓展', items: [
    { key: 'groups_hub', title: '群与群友', icon: Users },
    { key: 'typing_hub', title: '文库与跟打', icon: Trophy },
    { key: 'explore', title: '冲浪与足迹', icon: Compass },
  ] },
  { label: '通道与运维', items: [
    { key: 'channels', title: '通道与开关', icon: QrCode },
    { key: 'sys_ops', title: '系统与运维', icon: Settings },
  ] },
]
const ALL_ITEMS = NAV.flatMap((g) => g.items)

const NAV_ALIAS: Record<string, string> = {
  fmbot: 'skills',
  humanlike: 'brain',
  memory: 'brain',
  groups: 'groups_hub',
  members: 'groups_hub',
  behavior: 'groups_hub',
  library: 'typing_hub',
  typing: 'typing_hub',
  bili: 'explore',
  world: 'explore',
  qq: 'channels',
  plugins: 'channels',
  ops: 'sys_ops',
  proxy: 'sys_ops',
  config: 'sys_ops',
  security: 'sys_ops',
}

const SUB_TITLE: Record<string, string> = {
  humanlike: '拟人模式',
  memory: '人设与记忆',
  groups: '群与房间',
  members: '群友档案',
  behavior: 'FM 行为',
  library: '文库与赛文',
  typing: '跟打与番茄',
  bili: 'B站冲浪',
  world: '世界足迹',
  qq: 'QQ 连接',
  plugins: '策略开关',
  ops: '日志与运维',
  proxy: '代理节点',
  config: '配置中心',
  security: '安全与定时',
}

const CMD_SUB_ITEMS: NavItem[] = [
  { key: 'humanlike', title: '拟人模式', icon: Sparkles },
  { key: 'memory', title: '人设与记忆', icon: Brain },
  { key: 'groups', title: '群与房间', icon: Users },
  { key: 'members', title: '群友档案', icon: UserRound },
  { key: 'behavior', title: 'FM 行为', icon: SlidersHorizontal },
  { key: 'library', title: '文库与赛文', icon: BookOpen },
  { key: 'typing', title: '跟打与番茄', icon: Trophy },
  { key: 'bili', title: 'B站冲浪', icon: Tv },
  { key: 'world', title: '世界足迹', icon: Compass },
  { key: 'qq', title: 'QQ 连接', icon: QrCode },
  { key: 'plugins', title: '策略开关', icon: Puzzle },
  { key: 'ops', title: '日志与运维', icon: Activity },
  { key: 'proxy', title: '代理节点', icon: Globe },
  { key: 'config', title: '配置中心', icon: Settings },
  { key: 'security', title: '安全与定时', icon: ShieldCheck },
]

/* ── 全局确认框 ── */
type ConfirmReq = { title: string; desc?: string; danger?: boolean; resolve: (v: boolean) => void }
let pushConfirm: ((r: ConfirmReq) => void) | null = null
export function confirmAsk(title: string, desc?: string, danger?: boolean): Promise<boolean> {
  return new Promise((resolve) => {
    if (!pushConfirm) return resolve(window.confirm(title))
    pushConfirm({ title, desc, danger, resolve })
  })
}

/* ── 共享小组件 ── */
export function QQAvatar({ id, name, group, className }: { id?: any; name?: string; group?: boolean; className?: string }) {
  const url = qqAvatarUrl(id, group)
  const ch = String(name || id || '?').trim().slice(0, 1).toUpperCase()
  return (
    <Avatar className={cn('size-8 shrink-0', group ? 'rounded-lg' : 'rounded-full', className)}>
      {url ? <AvatarImage src={url} referrerPolicy='no-referrer' alt={ch} className='object-cover' /> : null}
      <AvatarFallback className='bg-primary/10 text-xs font-semibold text-primary'>{ch}</AvatarFallback>
    </Avatar>
  )
}

export function PageHeader({ title, desc, actions }: { title: string; desc?: ReactNode; actions?: ReactNode; compact?: boolean }) {
  if (!desc && !actions) return null
  return (
    <div className='fm-page-header mb-3 flex min-w-0 items-center gap-2'>
      <h1 className='sr-only'>{title}</h1>
      {desc ? <div className='min-w-0 flex-1 truncate text-[13px] text-muted-foreground'>{desc}</div> : <div className='flex-1' />}
      {actions ? <div className='fm-page-header-actions flex shrink-0 items-center gap-1.5 overflow-x-auto [-ms-overflow-style:none] [scrollbar-width:none] [&::-webkit-scrollbar]:hidden'>{actions}</div> : null}
    </div>
  )
}

export function PageSkeleton({ variant = 'cards' }: { variant?: 'overview' | 'cards' | 'chat' | 'table' }) {
  if (variant === 'overview') {
    return (
      <div className='space-y-5 animate-pulse'>
        <div className='h-24 rounded-2xl border bg-card/70' />
        <div className='grid gap-4 sm:grid-cols-2 lg:grid-cols-4'>
          {Array.from({ length: 4 }).map((_, i) => <div key={i} className='h-28 rounded-xl border bg-card/70' />)}
        </div>
        <div className='grid gap-4 lg:grid-cols-7'>
          <div className='h-64 rounded-xl border bg-card/70 lg:h-[26rem] lg:col-span-4' />
          <div className='h-64 rounded-xl border bg-card/70 lg:h-[26rem] lg:col-span-3' />
        </div>
      </div>
    )
  }
  if (variant === 'chat') {
    return (
      <div className='grid h-[calc(100dvh-11rem)] gap-4 lg:grid-cols-12 animate-pulse'>
        <div className='rounded-xl border bg-card/70 lg:col-span-4' />
        <div className='rounded-xl border bg-card/70 lg:col-span-8' />
      </div>
    )
  }
  if (variant === 'table') {
    return (
      <div className='space-y-4 animate-pulse'>
        <div className='h-14 rounded-xl border bg-card/70' />
        <div className='h-80 rounded-xl border bg-card/70' />
      </div>
    )
  }
  return (
    <div className='space-y-4 animate-pulse'>
      <div className='grid gap-4 md:grid-cols-2 lg:grid-cols-3'>
        {Array.from({ length: 6 }).map((_, i) => <div key={i} className='h-36 rounded-xl border bg-card/70' />)}
      </div>
    </div>
  )
}

export function Empty({ children }: { children: ReactNode }) {
  return (
    <div className='flex flex-col items-center justify-center gap-2 rounded-xl border border-dashed border-border/70 bg-muted/15 py-6 sm:py-10 text-center text-sm text-muted-foreground'>
      <div className='flex size-9 items-center justify-center rounded-full bg-muted/60 text-muted-foreground/80'>
        <Inbox className='size-4' />
      </div>
      <div>{children}</div>
    </div>
  )
}

export function ErrorState({ message, onRetry }: { message: string; onRetry?: () => void }) {
  return (
    <div className='flex flex-col items-center justify-center gap-3 rounded-xl border border-destructive/30 bg-destructive/5 py-10 text-center text-sm'>
      <div className='text-destructive'>{message || '加载失败'}</div>
      {onRetry ? <Button size='sm' variant='outline' onClick={onRetry}>重试</Button> : null}
    </div>
  )
}
export function RefreshStamp({ at }: { at?: number | null }) {
  if (!at) return null
  const d = new Date(at)
  const p = (n: number) => String(n).padStart(2, '0')
  return <span className='text-[11px] text-muted-foreground'>更新于 {p(d.getHours())}:{p(d.getMinutes())}:{p(d.getSeconds())}</span>
}
/* 页面数据自动刷新：可见时按间隔触发 fm:refresh 事件，各页监听或用此 hook */
export function useAutoRefresh(fn: () => void, intervalMs = 30000) {
  const ref = useRef(fn); ref.current = fn
  useEffect(() => {
    const tick = () => { if (document.visibilityState === 'visible') ref.current() }
    const t = window.setInterval(tick, intervalMs)
    const onVis = () => { if (document.visibilityState === 'visible') ref.current() }
    const onEvt = () => ref.current()
    document.addEventListener('visibilitychange', onVis)
    window.addEventListener('fm:refresh', onEvt)
    return () => { window.clearInterval(t); document.removeEventListener('visibilitychange', onVis); window.removeEventListener('fm:refresh', onEvt) }
  }, [intervalMs])
}

/* ── hash 路由 ── */
const LAST_ROUTE_KEY = 'fm-last-route'
const LAST_CHAT_KEY = 'fm-last-chat'
function useHashRoute() {
  const read = () => {
    const raw = (window.location.hash || '').replace(/^#\/?/, '').split(/[/?]/)[0]
    if (raw) return PAGES[raw] ? raw : 'overview'
    // 打开时无 hash：回到上次页面（深链 hash 优先，不覆盖）
    try {
      const last = localStorage.getItem(LAST_ROUTE_KEY) || ''
      if (PAGES[last]) return last
    } catch {}
    return 'overview'
  }
  const [route, setRoute] = useState(read)
  useEffect(() => {
    const on = () => setRoute(read())
    window.addEventListener('hashchange', on)
    return () => window.removeEventListener('hashchange', on)
  }, [])
  useEffect(() => {
    try { localStorage.setItem(LAST_ROUTE_KEY, route) } catch {}
    if (!window.location.hash) {
      try { window.history.replaceState(null, '', '#/' + route) } catch {}
    }
  }, [route])
  return route
}
export type LastChat = { id: string; kind: 'group' | 'private'; at: number }
export function readLastChat(): LastChat | null {
  try {
    const v = JSON.parse(localStorage.getItem(LAST_CHAT_KEY) || 'null')
    if (v && v.id) return { id: String(v.id), kind: v.kind === 'private' ? 'private' : 'group', at: Number(v.at || 0) }
  } catch {}
  return null
}
export function saveLastChat(id: string, kind: 'group' | 'private') {
  if (!id) return
  try { localStorage.setItem(LAST_CHAT_KEY, JSON.stringify({ id: String(id), kind, at: Date.now() })) } catch {}
}
/* 观察聊天页真实请求记录「上次会话」：只读 URL/响应副本，不改请求与响应。
   ChatPage 拉消息 GET /api/v2/messages?chat= 与后台发消息 actions/run 都带会话 id。 */
function installLastChatObserver() {
  const w = window as any
  if (w.__fmLastChatObserver) return
  w.__fmLastChatObserver = true
  const orig = window.fetch.bind(window)
  window.fetch = (async (input: any, init?: any) => {
    let chatId = ''
    let kind: 'group' | 'private' | '' = ''
    try {
      const url = new URL(typeof input === 'string' ? input : input?.url || '', window.location.origin)
      if (url.pathname === '/api/v2/messages' && url.searchParams.get('chat')) {
        chatId = url.searchParams.get('chat') || ''
      } else if (url.pathname === '/api/v2/actions/run' && typeof init?.body === 'string') {
        const body = JSON.parse(init.body)
        if (body?.name === 'send_message' && body?.chat_id) {
          chatId = String(body.chat_id)
          kind = body.kind === 'private' ? 'private' : 'group'
        }
      }
    } catch {}
    const res = await orig(input, init)
    if (chatId && res.ok) {
      if (kind) saveLastChat(chatId, kind)
      else {
        res.clone().json().then((data: any) => {
          const row = (data?.rows || [])[0]
          const k = row && (row.kind_key === 'ChatPrivate' || row.kind_key === 'ChatDirect')
            ? 'private'
            : row ? 'group' : (readLastChat()?.id === chatId ? readLastChat()!.kind : 'group')
          saveLastChat(chatId, k as 'group' | 'private')
        }).catch(() => saveLastChat(chatId, readLastChat()?.id === chatId ? readLastChat()!.kind : 'group'))
      }
    }
    return res
  }) as typeof window.fetch
}
export const go = (key: string) => { window.location.hash = '#/' + key }

/* ── 后台操作留痕（数据来自 GET /api/logs，撤销走既有真实接口） ── */
const AUDIT_LABELS: Record<string, string> = {
  'send:qq_group': '群聊发消息', 'send:qq_private': '私聊发消息',
  'delete:chats': '隐藏会话', 'restore:chats': '恢复隐藏会话',
  'hide:group': '隐藏群', 'leave:group': '退出群/删好友', 'remove:group': '移出群记录',
  'restore:groups': '恢复隐藏群', 'rename:group': '群改名',
  'approval:fmbot': '审批决定', 'social_decide:social': '社交事件决定', 'social_simulate:social': '社交事件模拟',
  'humanlike:fmbot': '拟人开关', 'set:triggers': '触发规则', 'set:persona': '人设修改',
  'cancel:scheduled': '取消定时', 'switch:model': '切换模型', 'set:capability': '群能力开关',
  'save:config.toml': '保存配置', 'save:memory': '保存记忆', 'delete:memory': '删除记忆',
  'create:tokens': '创建令牌', 'revoke:tokens': '撤销令牌', 'change_password:auth': '修改密码',
  'deploy:ops': '运维部署', 'rollback:ops': '运维回滚', 'backup:config.toml': '配置备份',
  'goal_add:fmbot': '新增目标', 'goal_complete:fmbot': '完成目标', 'heartbeat:fmbot': '手动心跳',
  'ask:fmbot': '向 FM 提问', 'reconcile:sync': '群/好友对账', 'digest:reports': '生成日报',
  'export:chat': '导出聊天', 'export:audit': '导出留痕', 'kick:sessions': '踢出会话',
  'restart:qq': '重启 QQ', 'refresh:qq.screen': '刷新 QQ 画面',
}
export function auditLabel(item: any): string {
  return AUDIT_LABELS[`${item?.action}:${item?.collection}`]
    || `${item?.collection || '后台'} · ${item?.action || '操作'}`
}
type UndoPlan = { undoable: boolean; label?: string; warn?: string; reason?: string; run?: () => Promise<any> }
export function undoPlan(item: any, history: any[]): UndoPlan {
  const action = String(item?.action || '')
  const collection = String(item?.collection || '')
  const itemId = String(item?.item_id || '')
  if ((action === 'hide' && collection === 'group') || (action === 'delete' && collection === 'chats')) {
    return {
      undoable: true, label: '恢复隐藏',
      warn: '后端只支持一次性恢复全部隐藏的群与会话，无法只恢复这一个。继续？',
      run: () => fmPost('/api/v2/group/leave', { mode: 'restore_all' }),
    }
  }
  if (action === 'humanlike' && collection === 'fmbot') {
    const m = itemId.match(/^(.*):(true|false)$/i)
    if (m) {
      const enabled = m[2].toLowerCase() !== 'true'
      return {
        undoable: true, label: enabled ? '重新开启拟人' : '重新关闭拟人',
        run: () => fmPost('/api/v2/fmbot/humanlike', { scope: m[1], chat_id: m[1], enabled }),
      }
    }
    return { undoable: false, reason: '留痕未记录开关范围，无法自动撤销' }
  }
  if (action === 'switch' && collection === 'model') {
    const idx = history.indexOf(item)
    const prev = history.slice(idx + 1).find((x) => x?.action === 'switch' && x?.collection === 'model' && String(x?.item_id || '') !== itemId)
    if (prev) {
      const [provider, effort] = String(prev.item_id).split(':')
      return {
        undoable: true, label: `切回 ${prev.item_id}`,
        warn: `将模型切回上一次的 ${prev.item_id}？`,
        run: () => fmPost('/api/v2/models/switch', { provider, effort: effort || '' }),
      }
    }
    return { undoable: false, reason: '留痕中没有上一个模型，无法切回' }
  }
  if (action === 'create' && collection === 'tokens' && itemId) {
    return {
      undoable: true, label: '撤销该令牌', warn: '撤销后该访问令牌立即失效。继续？',
      run: () => fmDelete('/api/auth/tokens/' + encodeURIComponent(itemId)),
    }
  }
  const reasons: Record<string, string> = {
    send: '消息已发出，无法撤回', leave: '已退群/删好友，无法自动恢复', remove: '记录已移出，无法自动恢复',
    approval: '审批决定已生效，不可撤销', social_decide: '决定已生效，不可撤销',
    cancel: '定时已取消，原任务无法恢复', save: '留痕未记录修改前内容，无法自动回滚',
    delete: '删除内容未留档，无法恢复', rename: '留痕未记录原名称', set: '留痕未记录修改前的值',
    deploy: '部署不可在此撤销', rollback: '回滚不可在此撤销', restart: '重启已执行',
    revoke: '令牌已撤销，无法恢复', change_password: '密码修改不可撤销',
    kick: '会话已踢出', goal_complete: '目标完成不可撤销',
  }
  return { undoable: false, reason: reasons[action] || '该操作不可撤销' }
}

function AuditDrawer({ open, onOpenChange }: { open: boolean; onOpenChange: (o: boolean) => void }) {
  const [items, setItems] = useState<any[]>([])
  const [loading, setLoading] = useState(false)
  const [err, setErr] = useState('')
  const [filter, setFilter] = useState('')
  const [busy, setBusy] = useState('')
  const load = useCallback(async () => {
    setLoading(true); setErr('')
    try {
      const r: any = await fmGet('/api/logs?limit=200', 15000)
      setItems(Array.isArray(r?.items) ? r.items : [])
    } catch (e: any) { setErr(e?.message || '留痕加载失败') } finally { setLoading(false) }
  }, [])
  useEffect(() => { if (open) load() }, [open, load])
  const shown = items.filter((it) => {
    const q = filter.trim().toLowerCase()
    if (!q) return true
    return `${auditLabel(it)} ${it.action} ${it.collection} ${it.item_id} ${it.actor}`.toLowerCase().includes(q)
  })
  const doUndo = async (item: any, plan: UndoPlan) => {
    if (!plan.run) return
    if (!(await confirmAsk(`撤销「${auditLabel(item)}」？`, plan.warn || '将通过对应接口执行反向操作。'))) return
    const key = `${item.at}:${item.action}:${item.item_id}`
    setBusy(key)
    try {
      await plan.run()
      toast.success('已撤销：' + auditLabel(item))
      window.dispatchEvent(new Event('fm:refresh'))
      await load()
    } catch (e: any) { toast.error('撤销失败：' + (e?.message || e)) } finally { setBusy('') }
  }
  return (
    <Sheet open={open} onOpenChange={onOpenChange}>
      <SheetContent side='right' className='w-[92vw] max-w-md gap-0 p-0'>
        <SheetHeader className='border-b pr-12'>
          <SheetTitle>后台操作留痕</SheetTitle>
          <SheetDescription>
            最近 {items.length} 条后台写操作（时间 / 操作 / 对象 / 结果）。现有留痕在操作成功后写入，失败操作暂不留痕。
          </SheetDescription>
          <div className='flex gap-2 pt-1'>
            <input value={filter} onChange={(e) => setFilter(e.target.value)} placeholder='筛选操作 / 对象…'
              className='h-9 min-w-0 flex-1 rounded-md border bg-background px-3 text-sm outline-hidden focus:ring-2 focus:ring-ring/40' />
            <Button size='sm' variant='outline' className='h-9' onClick={load} disabled={loading}>刷新</Button>
          </div>
        </SheetHeader>
        <div className='min-h-0 flex-1 overflow-y-auto px-4 py-3'>
          {loading && <div className='py-8 text-center text-sm text-muted-foreground'>加载中…</div>}
          {err && !loading && <ErrorState message={err} onRetry={load} />}
          {!loading && !err && shown.length === 0 && <Empty>没有匹配的留痕</Empty>}
          <div className='space-y-2'>
            {shown.map((item, i) => {
              const plan = undoPlan(item, items)
              const key = `${item.at}:${item.action}:${item.item_id}:${i}`
              const when = item.at ? new Date(Number(item.at) * 1000).toLocaleString('zh-CN', { hour12: false }) : '—'
              return (
                <div key={key} className='rounded-lg border bg-card px-3 py-2.5 text-sm'>
                  <div className='flex items-center gap-2'>
                    <span className='font-medium'>{auditLabel(item)}</span>
                    <span className='rounded-full bg-emerald-500/10 px-1.5 py-0.5 text-[11px] font-medium text-emerald-600 dark:text-emerald-400'>
                      {item.result || '已执行'}
                    </span>
                    <span className='ml-auto shrink-0 text-[11px] text-muted-foreground'>{when}</span>
                  </div>
                  <div className='mt-1 break-all text-xs text-muted-foreground'>
                    对象：{String(item.item_id || '—')} · 操作者：{String(item.actor || 'admin')}
                  </div>
                  <div className='mt-2 flex items-center gap-2'>
                    {plan.undoable ? (
                      <Button size='sm' variant='outline' className='h-7 text-xs' disabled={busy === key}
                        onClick={() => doUndo(item, plan)}>
                        <Undo2 className='mr-1 size-3.5' />{busy === key ? '撤销中…' : plan.label || '撤销'}
                      </Button>
                    ) : (
                      <span className='text-[11px] text-muted-foreground'>不可撤销：{plan.reason}</span>
                    )}
                  </div>
                </div>
              )
            })}
          </div>
        </div>
      </SheetContent>
    </Sheet>
  )
}

/* ── 主应用 ── */
export function FmApp() {
  const route = useHashRoute()
  const navKey = NAV_ALIAS[route] || route
  const [dark, setDark] = useState(true)
  const [drawerOpen, setDrawerOpen] = useState(false)
  const [collapsed, setCollapsed] = useState(() => localStorage.getItem('fm-v6-sidebar') === '1')
  const [online, setOnline] = useState(true)
  const [syncAt, setSyncAt] = useState<number | null>(null)
  const [alerts, setAlerts] = useState<any[]>([])
  const [socialPending, setSocialPending] = useState(0)
  const [activeModel, setActiveModel] = useState('')
  // 侧栏真在线：unknown=还没探到（不装在线）；online=fmbot+桥都活；其余明说哪边挂了
  const [botStatus, setBotStatus] = useState<'unknown' | 'online' | 'fmbot_offline' | 'bridge_offline' | 'admin_offline'>('unknown')
  const [cmdOpen, setCmdOpen] = useState(false)
  const [cmdQuery, setCmdQuery] = useState('')
  const [cmdLoading, setCmdLoading] = useState(false)
  const [cmdErr, setCmdErr] = useState('')
  const [cmdResults, setCmdResults] = useState<{ chats: any[]; members: any[]; messages: any[] }>({ chats: [], members: [], messages: [] })
  const chatsCache = useRef<{ at: number; items: any[] }>({ at: 0, items: [] })
  const [auditOpen, setAuditOpen] = useState(false)
  const [notifyOpen, setNotifyOpen] = useState(false)
  const [notifyRead, setNotifyRead] = useState<Record<string, string>>(() => {
    try { const v = JSON.parse(localStorage.getItem('fm-notify-read-v1') || '{}'); return v && typeof v === 'object' ? v : {} } catch { return {} }
  })
  const [notify, setNotify] = useState<any>({ errs: null, quota: null, loading: false, at: 0 })
  const quotaAt = useRef(0)
  const [pageNonce, setPageNonce] = useState(0)
  const prevRoute = useRef('')
  const [confirmReq, setConfirmReq] = useState<ConfirmReq | null>(null)
  const assetVer = useRef('')

  useEffect(() => { pushConfirm = setConfirmReq; return () => { pushConfirm = null } }, [])
  // 通知已读：服务端为准（跨浏览器），localStorage 仅兜底
  useEffect(() => {
    fmGet('/api/v2/notify/read', 8000).then((r: any) => {
      const read = r?.read
      if (read && typeof read === 'object') setNotifyRead((prev) => {
        const next = { ...prev, ...read }
        try { localStorage.setItem('fm-notify-read-v1', JSON.stringify(next)) } catch {}
        return next
      })
    }).catch(() => {})
  }, [])
  useEffect(() => { installLastChatObserver() }, [])
  // 进入聊天页前同步种子「上次会话」，ChatPage 挂载时即恢复（⌘K 跳转已设目标时不覆盖）
  if (route === 'chat' && prevRoute.current !== 'chat' && window.innerWidth >= 768) { // 手机点聊天先选会话；明确入口已设目标不受影响
    try {
      if (!sessionStorage.getItem('fm-chat-target')) {
        const last = readLastChat()
        if (last) sessionStorage.setItem('fm-chat-target', JSON.stringify({ id: last.id, kind: last.kind }))
      }
    } catch {}
  }
  prevRoute.current = route
  useEffect(() => {
    document.documentElement.classList.toggle('dark', dark)
    localStorage.setItem('fm-v6-theme', dark ? 'dark' : 'light'); localStorage.setItem('fm-admin-theme', dark ? 'dark' : 'light')
  }, [dark])
  useEffect(() => {
    localStorage.setItem('fm-v6-sidebar', collapsed ? '1' : '0')
  }, [collapsed])

  const ping = useCallback(async () => {
    try {
      const h: any = await fmGet('/api/health', 6000)
      setOnline(true); setSyncAt(Date.now())
      fmGet('/api/v2/sync/status', 8000).then((st: any) => {
        setAlerts(Array.isArray(st?.alerts) ? st.alerts : [])
        setSocialPending(Number(st?.badges?.pending ?? (Number(st?.fmbot?.social_pending || 0) + Number(st?.fmbot?.pending_approvals || 0))))
      }).catch(() => {})
      fmGet('/api/errors/stats', 8000).then((e: any) => setNotify((n: any) => ({ ...n, errs: e, at: Date.now() }))).catch(() => {})
      if (Date.now() - quotaAt.current > 120000) {
        quotaAt.current = Date.now()
        fmGet('/api/v2/models/quota', 20000).then((q: any) => setNotify((n: any) => ({ ...n, quota: q }))).catch(() => {})
      }
      setActiveModel(h?.bridge_online ? String(h?.active_model || '') : '')
      setBotStatus(h?.bot_online ? 'online' : !h?.fmbot_online ? 'fmbot_offline' : 'bridge_offline')
      // 版本更新由 UpdateChecker 处理（有未发送输入时不强制刷新）
      if (h?.asset_ver) assetVer.current = String(h.asset_ver)
    } catch { setOnline(false); setBotStatus('admin_offline'); setActiveModel('') }
  }, [])
  useEffect(() => {
    ping()
    const t = window.setInterval(() => { if (document.visibilityState === 'visible') ping() }, 30000)
    const onVis = () => { if (document.visibilityState === 'visible') ping() }
    document.addEventListener('visibilitychange', onVis)
    window.addEventListener('online', onVis)
    return () => { window.clearInterval(t); document.removeEventListener('visibilitychange', onVis); window.removeEventListener('online', onVis) }
  }, [ping])

  useEffect(() => {
    const on = (e: KeyboardEvent) => {
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'k') { e.preventDefault(); setCmdOpen((o) => !o) }
    }
    window.addEventListener('keydown', on)
    return () => window.removeEventListener('keydown', on)
  }, [])

  /* ⌘K 全局搜索：群/私聊会话（/api/v2/chats）+ 人（/api/v2/members）+ 消息（/api/v2/messages） */
  useEffect(() => {
    if (!cmdOpen) return
    const q = cmdQuery.trim()
    if (!q) { setCmdResults({ chats: [], members: [], messages: [] }); setCmdErr(''); setCmdLoading(false); return }
    let cancelled = false
    setCmdLoading(true)
    const t = window.setTimeout(async () => {
      const loadChats = async () => {
        if (Date.now() - chatsCache.current.at < 60000 && chatsCache.current.items.length) return chatsCache.current.items
        const r: any = await fmGet('/api/v2/chats', 15000)
        const items = Array.isArray(r?.items) ? r.items : []
        chatsCache.current = { at: Date.now(), items }
        return items
      }
      const [chatsR, membersR, messagesR] = await Promise.allSettled([
        loadChats(),
        fmGet('/api/v2/members?q=' + encodeURIComponent(q), 15000),
        fmGet(`/api/v2/messages?q=${encodeURIComponent(q)}&limit=8`, 15000),
      ])
      if (cancelled) return
      const ql = q.toLowerCase()
      const chats = chatsR.status === 'fulfilled'
        ? chatsR.value.filter((c: any) => `${c.name || ''} ${c.chat_id} ${c.preview || ''}`.toLowerCase().includes(ql)).slice(0, 8)
        : []
      const membersRaw = membersR.status === 'fulfilled' ? (membersR.value?.matches || membersR.value?.items || []) : []
      const members = (Array.isArray(membersRaw) ? membersRaw : []).slice(0, 8)
      const messages = messagesR.status === 'fulfilled' ? (messagesR.value?.rows || []).slice(0, 8) : []
      setCmdResults({ chats, members, messages })
      const failed = [chatsR, membersR, messagesR].filter((r) => r.status === 'rejected').length
      setCmdErr(failed === 3 ? '搜索接口全部失败，请检查后台连接' : failed ? '部分搜索结果加载失败' : '')
      setCmdLoading(false)
    }, 300)
    return () => { cancelled = true; window.clearTimeout(t) }
  }, [cmdOpen, cmdQuery])

  const jumpToChat = useCallback((id: string, kind: 'group' | 'private') => {
    if (!id) return
    try { sessionStorage.setItem('fm-chat-target', JSON.stringify({ id: String(id), kind })) } catch {}
    saveLastChat(String(id), kind)
    setCmdOpen(false)
    setPageNonce((n) => n + 1) // 已在聊天页时也重挂载以消费跳转目标
    go('chat')
  }, [])
  const jumpToMember = useCallback((member: any) => {
    const uid = String(member?.user_id || member?.id || member?.sender_id || '')
    const priv = chatsCache.current.items.find((c: any) => c.kind === 'private' && String(c.chat_id) === uid)
    if (uid && priv) { jumpToChat(uid, 'private'); return }
    try { sessionStorage.setItem('fm-member-target', JSON.stringify({ id: uid })) } catch {}
    setCmdOpen(false)
    setPageNonce((n) => n + 1)
    go('members')
  }, [jumpToChat])

  const logout = async () => {
    if (!(await confirmAsk('退出登录？', '将清除当前后台登录态并返回登录页。'))) return
    await fetch('/api/logout', { method: 'POST', credentials: 'same-origin' }).catch(() => {})
    window.location.href = '/login'
  }

  const Page = PAGES[route] || PAGES.overview
  const current = ALL_ITEMS.find((i) => i.key === navKey)
  const currentGroup = NAV.find((g) => g.items.some((i) => i.key === navKey))
  const subTitle = SUB_TITLE[route]
  const alertCount = alerts.length + (online ? 0 : 1)
  const channelAlerts = alerts.filter((a: any) => a?.service === 'onebot').length
  const sysAlerts = alertCount - channelAlerts
  const badgeFor = (key: string): number =>
    key === 'skills' ? socialPending : key === 'sys_ops' ? sysAlerts : key === 'channels' ? channelAlerts : 0
  const errTrend: any[] = notify.errs?.trend || []
  const errToday = errTrend.length ? Number(errTrend[errTrend.length - 1].count) || 0 : 0
  const err7 = errTrend.reduce((a: number, d: any) => a + (Number(d.count) || 0), 0)
  const slowToday = Number(notify.errs?.slow_today || 0)
  const quotaWarnBars = (notify.quota?.account_cards || []).flatMap((c: any) => (c.bars || []).filter((b: any) => b.status === 'warn' || b.status === 'danger').map((b: any) => ({ ...b, card: c.title || c.name || c.id || '' })))
  const slowTop = (notify.errs?.slow_by_path || [])[0]
  const notifyItems: { key: string; title: string; desc: string; tone: string; goKey: string }[] = [
    ...(socialPending > 0 ? [{ key: 'pending', title: `待审 ${socialPending} 条`, desc: '好友/入群/高危操作待批准', tone: 'amber', goKey: 'skills' }] : []),
    ...(!online ? [{ key: 'offline', title: '与后台连接断开', desc: '正在自动重连', tone: 'rose', goKey: 'sys_ops' }] : []),
    ...(online && botStatus === 'fmbot_offline' ? [{ key: 'bot-offline', title: 'FM Bot 离线', desc: 'fmbot health 探不到，群消息不会回复', tone: 'rose', goKey: 'sys_ops' }] : []),
    ...(online && botStatus === 'bridge_offline' ? [{ key: 'bridge-offline', title: '模型桥离线', desc: 'agy 桥 health 探不到，模型不可用', tone: 'rose', goKey: 'sys_ops' }] : []),
    ...alerts.map((a: any, i: number) => ({ key: 'alert' + i, title: String(a.message || '服务异常'), desc: String(a.service || '异常告警'), tone: 'rose', goKey: a.service === 'onebot' ? 'channels' : 'sys_ops' })),
    ...(errToday > 0 ? [{ key: 'err', title: `今日异常 ${errToday} 条`, desc: `7 日共 ${err7} 条，点开看明细`, tone: 'rose', goKey: 'overview' }] : []),
    ...(slowToday > 0 ? [{ key: 'slow', title: `慢接口 ${slowToday} 条`, desc: slowTop ? `最频 ${slowTop.path} ×${slowTop.count} · P95 ${Math.round((slowTop.p95_ms || 0) / 100) / 10}s，点开看排行` : '今日慢请求，点开看明细', tone: 'muted', goKey: 'overview' }] : []),
    ...quotaWarnBars.map((b: any) => ({ key: `quota:${b.card}:${b.label || ''}`, title: `额度告警 · ${b.label || b.card}`, desc: `${b.card} 剩余 ${b.pct_text || ''}`, tone: b.status === 'danger' ? 'rose' : 'amber', goKey: 'models' })),
  ]
  const notifyFp = (it: { key: string; title: string; desc: string }) => `${it.title}|${it.desc}`
  const unreadNotify = notifyItems.filter((it) => notifyRead[it.key] !== notifyFp(it))
  const badgeTotal = unreadNotify.length
  // 打开通知面板即已读：持久化每条指纹，同条目（含数量未变）不再亮红点，新条目/数量变化才再亮
  useEffect(() => {
    if (!notifyOpen || notifyItems.length === 0) return
    setNotifyRead((prev) => {
      let changed = false
      const next = { ...prev }
      for (const it of notifyItems) { const fp = notifyFp(it); if (next[it.key] !== fp) { next[it.key] = fp; changed = true } }
      if (!changed) return prev
      try { localStorage.setItem('fm-notify-read-v1', JSON.stringify(next)) } catch {}
      fmPost('/api/v2/notify/read', { read: next }, 8000).catch(() => {})
      return next
    })
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [notifyOpen, notifyItems.map((it) => it.key + notifyFp(it)).join('\n')])
  const NavBadge = ({ n, collapsedDot }: { n: number; collapsedDot?: boolean }) => n <= 0 ? null : collapsedDot ? (
    <span className='absolute top-1 right-1 size-2 rounded-full bg-rose-500 ring-2 ring-sidebar' aria-label={`${n} 条待处理`} />
  ) : (
    <span className='ml-auto shrink-0 rounded-full bg-rose-500 px-1.5 py-px text-[10px] leading-4 font-bold text-white'>{n > 99 ? '99+' : n}</span>
  )

  return (
    <div className='flex min-h-dvh w-full bg-sidebar'>
      {/* 侧边栏 */}
      <aside className={cn('fm-sidebar sticky top-0 hidden h-svh shrink-0 flex-col transition-[width] duration-200 md:flex', collapsed ? 'w-[68px] xl:w-[74px]' : 'w-60 xl:w-64')}>
        <div className={cn('flex h-14 items-center gap-3 px-4 md:h-16', collapsed && 'justify-center px-2')}>
          <img src='/static/images/fm-avatar-256.webp' srcSet='/static/images/fm-avatar-128.webp 128w, /static/images/fm-avatar-256.webp 256w' alt='FM' className='size-10 shrink-0 rounded-full object-cover' />
          {!collapsed && (
            <div className='min-w-0 flex-1 leading-tight'>
              <div className='truncate text-xl font-semibold tracking-tight'>FM</div>
              <div className='truncate text-[11px] font-medium tracking-wider text-muted-foreground uppercase'>FMBot Agent</div>
            </div>
          )}
        </div>
        <nav className='flex-1 overflow-y-auto px-3 pb-4'>
          {NAV.map((g) => (
            <div key={g.label} className='mt-5'>
              {!collapsed && (
                <div className='px-3 pb-2 text-[11px] font-semibold tracking-wider text-muted-foreground/65 uppercase'>{g.label}</div>
              )}
              <div className='space-y-1'>
                {g.items.map((it) => {
                  const Icon = it.icon
                  const active = it.key === navKey
                  return (
                    <a key={it.key} ref={(el) => { if (el && it.key === navKey) el.scrollIntoView({ block: 'nearest', inline: 'center' }) }} href={'#/' + it.key} title={collapsed ? it.title : undefined}
                      className={cn(
                        'group relative flex h-11 items-center gap-3.5 rounded-full px-4 text-[15px] transition-all',
                        collapsed && 'justify-center px-0',
                        active
                          ? 'bg-[#2c2c2e] font-semibold text-white'
                          : 'text-foreground/85 hover:bg-[#1c1c1e] hover:text-white',
                      )}>
                      
                      <Icon className={cn('size-[22px] shrink-0', active ? 'text-white' : 'text-foreground/85')} />
                      {!collapsed && <span className='truncate'>{it.title}</span>}
                      <NavBadge n={badgeFor(it.key)} collapsedDot={collapsed} />
                    </a>
                  )
                })}
              </div>
            </div>
          ))}
        </nav>
        <div className='p-2.5'>
          <div className={cn('flex items-center gap-2.5 rounded-full bg-[#1c1c1e] p-2', collapsed && 'justify-center p-1.5')}>
            <div className='relative shrink-0'>
              <QQAvatar id='3471095459' name='FM' className='size-9 ring-1 ring-border' />
              <span className={cn('absolute -right-0.5 -bottom-0.5 size-2.5 rounded-full ring-2 ring-background', botStatus === 'online' ? 'bg-emerald-500' : botStatus === 'unknown' ? 'bg-zinc-500' : 'bg-rose-500')} />
            </div>
            {!collapsed && (
              <>
                <div className='min-w-0 flex-1 leading-tight'>
                  <div className='flex items-center gap-1.5 text-sm font-semibold'>
                    <span className='truncate'>FM Bot</span>
                    <span className={cn('text-[11px] font-normal', botStatus === 'online' ? 'text-emerald-600 dark:text-emerald-400' : botStatus === 'unknown' ? 'text-muted-foreground' : 'text-rose-500')}>
                      {botStatus === 'online' ? '在线' : botStatus === 'unknown' ? '检测中' : '离线'}
                    </span>
                  </div>
                  <div className='truncate font-mono text-[11px] text-muted-foreground'>
                    {botStatus === 'online' ? (activeModel || '模型未知')
                      : botStatus === 'unknown' ? '正在探 fmbot + 桥…'
                      : botStatus === 'fmbot_offline' ? 'fmbot 离线'
                      : botStatus === 'bridge_offline' ? '桥离线，模型不可用'
                      : '与后台断开'}
                  </div>
                </div>
                <Button variant='ghost' size='icon' className='size-7 shrink-0 text-muted-foreground hover:text-destructive' onClick={logout} title='退出登录'>
                  <LogOut className='size-3.5' />
                </Button>
              </>
            )}
          </div>
        </div>
      </aside>

      {/* 主内容 */}
      <div className='flex min-w-0 flex-1 flex-col'>
        <main className='fm-main flex min-h-full flex-1 flex-col bg-black'>
          <header className='fm-topbar sticky top-0 z-20 flex h-14 items-center gap-1.5 px-2.5 pt-[env(safe-area-inset-top)] sm:gap-3 sm:px-4 md:h-16 md:px-6 xl:px-8'>
            <Button variant='ghost' size='icon' className='hidden size-8 text-muted-foreground hover:text-foreground md:inline-flex'
              onClick={() => setCollapsed((c) => !c)} title={collapsed ? '展开侧栏' : '收起侧栏'}>
              {collapsed ? <PanelLeftOpen className='size-4' /> : <PanelLeftClose className='size-4' />}
            </Button>
            <Button variant='ghost' size='icon' aria-label='打开菜单' className='size-10 shrink-0 rounded-full bg-[#1c1c1e] text-white md:hidden' onClick={() => setDrawerOpen(true)}>
              <Menu className='size-5' />
            </Button>
            <img src='/static/images/fm-avatar-128.webp' alt='FM' className='size-9 shrink-0 rounded-full object-cover md:hidden' />
            <div className='flex min-w-0 items-center gap-1.5 text-sm md:text-[15px]'>
              <span className='hidden text-muted-foreground sm:inline'>{currentGroup?.label || 'FM Studio'}</span>
              <span className='hidden text-muted-foreground/40 sm:inline'>/</span>
              <span className='truncate font-semibold text-foreground'>{current?.title}</span>
              {subTitle && (
                <>
                  <span className='text-muted-foreground/40'>/</span>
                  <span className='text-xs text-muted-foreground'>{subTitle}</span>
                </>
              )}
            </div>
            <div className='ml-auto flex items-center gap-1 sm:gap-2'>
              <Button variant='outline' size='sm' aria-label='快速跳转页面' className='hidden justify-center gap-2 rounded-lg border-border/80 bg-muted/35 text-muted-foreground hover:bg-muted/60 md:inline-flex md:h-9 md:w-64 md:justify-start' onClick={() => setCmdOpen(true)}>
                <Search className='size-4 md:size-3.5' /><span className='hidden text-[13px] md:inline'>搜群 / 人 / 消息…</span>
                <kbd className='ml-auto hidden rounded border bg-background px-1.5 font-mono text-[10px] shadow-2xs md:inline'>⌘K</kbd>
              </Button>
              <Button variant='outline' size='icon' className='relative size-8 rounded-full border-transparent bg-[#1c1c1e] hover:bg-[#2c2c2e] md:size-9'
                title={badgeTotal > 0 ? `待处理通知 ${badgeTotal} 条` : '待处理通知：暂无'}
                aria-label={badgeTotal > 0 ? `待处理通知 ${badgeTotal} 条` : '待处理通知，暂无'}
                data-testid='fm-notify-bell'
                onClick={() => { setNotifyOpen(true); ping() }}>
                <Bell className='size-4' />
                {badgeTotal > 0 && (
                  <span className='absolute -top-1.5 -right-1.5 flex h-4 min-w-4 items-center justify-center rounded-full bg-rose-500 px-1 text-[10px] font-bold text-white ring-2 ring-background'>
                    {badgeTotal > 99 ? '99+' : badgeTotal}
                  </span>
                )}
              </Button>
              <Button variant='outline' size='icon' className='hidden size-8 rounded-full border-transparent bg-[#1c1c1e] hover:bg-[#2c2c2e] md:inline-flex md:size-9'
                title='后台操作留痕' aria-label='后台操作留痕' onClick={() => setAuditOpen(true)}>
                <ScrollText className='size-4' />
              </Button>
              <Button variant='outline' size='icon' className='size-8 rounded-full border-transparent bg-[#1c1c1e] hover:bg-[#2c2c2e] md:size-9' title='立即刷新当前页数据'
                onClick={() => { ping(); window.dispatchEvent(new Event('fm:refresh')) }}>
                <RefreshCw className='size-4' />
              </Button>
            </div>
          </header>
          {(!online || alerts.length > 0) && (
            <div className='flex flex-wrap items-center gap-2 border-b border-amber-500/30 bg-amber-500/10 px-3 py-2 text-xs sm:px-4 md:px-6' role='alert'>
              <span className='font-medium text-amber-700 dark:text-amber-400'>{!online ? '与后台连接断开，正在自动重连…' : alerts.map((a: any) => a.message).join('；')}</span>
              <button type='button' className='underline underline-offset-2' onClick={() => { ping(); window.dispatchEvent(new Event('fm:refresh')) }}>立即重试</button>
              <button type='button' className='underline underline-offset-2' onClick={() => go('ops')}>自检</button>
              {socialPending > 0 && <button type='button' className='underline underline-offset-2' onClick={() => go('skills')}>待审批 {socialPending}</button>}
            </div>
          )}
          <div key={navKey + '-' + pageNonce} data-fm-page={navKey} className='fm-page-body fm-page-enter flex-1 px-3 pt-3 pb-[calc(5.5rem+env(safe-area-inset-bottom))] sm:px-4 sm:pt-6 md:px-6 md:py-6 xl:px-8 2xl:px-10'>
            <PageErrorBoundary resetKey={route} onBack={() => go('overview')}><Suspense fallback={<PageSkeleton />}><Page /></Suspense></PageErrorBoundary>
          </div>
        </main>
      </div>

      {/* 手机底部导航 */}
      <nav aria-label='底部导航' className='fm-bottomnav fixed z-30 md:hidden'>
        <div className='flex h-14 items-stretch'>
          {[
            { key: 'overview', title: '概览', icon: LayoutDashboard },
            { key: 'chat', title: '聊天', icon: MessagesSquare },
            { key: 'history', title: '历史', icon: History },
            { key: 'groups_hub', title: '群友', icon: Users },
            { key: 'skills', title: '技能', icon: Sparkles },
            { key: 'explore', title: '冲浪', icon: Compass },
            { key: 'sys_ops', title: '运维', icon: Settings },
          ].map((it) => {
            const Icon = it.icon
            // 底导航只有 7 项：日报/模型/拟人/文库/通道页按所属分组高亮对应项，不再全灭
            const BOTTOM_GROUP: Record<string, string> = { report: 'history', models: 'skills', brain: 'skills', typing_hub: 'groups_hub', channels: 'sys_ops' }
            const active = it.key === navKey || BOTTOM_GROUP[navKey] === it.key
            const n = badgeFor(it.key)
            return (
              <a key={it.key} href={'#/' + it.key} aria-current={active ? 'page' : undefined}
                className={cn('relative flex min-w-0 flex-1 flex-col items-center justify-center gap-0.5 text-[11px] font-medium transition-colors',
                  active ? 'text-white' : 'text-muted-foreground')}>
                <span className='relative'>
                  <Icon className='size-5' />
                  {n > 0 && (
                    <span className='absolute -top-1.5 -right-2.5 flex h-4 min-w-4 items-center justify-center rounded-full bg-rose-500 px-1 text-[10px] font-bold text-white ring-2 ring-background'>
                      {n > 99 ? '99+' : n}
                    </span>
                  )}
                </span>
                {it.title}
                
              </a>
            )
          })}
        </div>
      </nav>


      <Sheet open={drawerOpen} onOpenChange={setDrawerOpen}>
        <SheetContent side='left' className='fm-drawer w-[86vw] max-w-sm gap-0 overflow-y-auto bg-black p-5 pt-[calc(1.25rem+env(safe-area-inset-top))]'>
          <SheetHeader className='p-0 pb-2 text-left'>
            <SheetTitle className='text-[28px] font-semibold'>FM</SheetTitle>
            <div className='flex items-center gap-2 pt-1 text-[13px]'>
              <span className={cn('size-2.5 rounded-full', botStatus === 'online' ? 'bg-emerald-500' : botStatus === 'unknown' ? 'bg-zinc-500' : 'bg-rose-500')} />
              <span className={botStatus === 'online' ? 'text-emerald-500' : botStatus === 'unknown' ? 'text-muted-foreground' : 'text-rose-500'}>
                {botStatus === 'online' ? '在线' : botStatus === 'unknown' ? '检测中' : '离线'}
              </span>
              <span className='truncate font-mono text-[12px] text-muted-foreground'>
                {botStatus === 'online' ? (activeModel || '模型未知')
                  : botStatus === 'fmbot_offline' ? 'fmbot 离线'
                  : botStatus === 'bridge_offline' ? '桥离线，模型不可用'
                  : botStatus === 'admin_offline' ? '与后台断开' : ''}
              </span>
            </div>
          </SheetHeader>
          {NAV.map((g) => (
            <div key={g.label} className='mt-6'>
              <div className='pb-2 text-sm text-muted-foreground'>{g.label}</div>
              <div className='space-y-1'>
                {g.items.map((it) => {
                  const Icon = it.icon
                  const active = it.key === navKey
                  return (
                    <a key={it.key} href={'#/' + it.key} aria-current={active ? 'page' : undefined} onClick={() => setDrawerOpen(false)}
                      className={cn('flex h-12 items-center gap-4 rounded-full px-4 text-[17px]', active ? 'bg-[#2c2c2e] font-semibold text-white' : 'text-foreground/90')}>
                      <Icon className='size-6 shrink-0' /><span className='truncate'>{it.title}</span>
                      <NavBadge n={badgeFor(it.key)} />
                    </a>
                  )
                })}
              </div>
            </div>
          ))}
        </SheetContent>
      </Sheet>

      <Sheet open={notifyOpen} onOpenChange={setNotifyOpen}>
        <SheetContent side='right' className='w-[92vw] max-w-sm gap-0 overflow-y-auto bg-black p-5' data-testid='fm-notify-panel'>
          <SheetHeader className='p-0 pb-3 text-left'>
            <SheetTitle className='text-xl font-semibold'>待处理通知</SheetTitle>
            <SheetDescription>{notifyItems.length > 0 ? `${notifyItems.length} 条需要留意` : '暂无待处理'}</SheetDescription>
          </SheetHeader>
          {notifyItems.length === 0 ? (
            <div className='rounded-3xl bg-[#1c1c1e] px-4 py-8 text-center text-sm text-muted-foreground'>暂无待处理消息</div>
          ) : (
            <div className='space-y-2'>
              {notifyItems.map((it) => (
                <button key={it.key} type='button' data-testid='fm-notify-item'
                  className='flex w-full items-center gap-3 rounded-3xl bg-[#1c1c1e] px-4 py-3.5 text-left active:bg-[#2c2c2e]'
                  onClick={() => { setNotifyOpen(false); go(it.goKey); if (it.key === 'err' || it.key === 'slow') window.setTimeout(() => window.dispatchEvent(new Event('fm:open-errors')), 120) }}>
                  <span className={cn('size-2.5 shrink-0 rounded-full', it.tone === 'rose' ? 'bg-rose-500' : it.tone === 'amber' ? 'bg-amber-500' : 'bg-zinc-500')} />
                  <span className='min-w-0 flex-1'>
                    <span className='block truncate text-[15px] font-medium text-white'>{it.title}</span>
                    <span className='block truncate text-[13px] text-muted-foreground'>{it.desc}</span>
                  </span>
                  <span className='shrink-0 text-muted-foreground'>›</span>
                </button>
              ))}
            </div>
          )}
        </SheetContent>
      </Sheet>

      <AuditDrawer open={auditOpen} onOpenChange={setAuditOpen} />

      {/* ⌘K 命令面板 */}
      <CommandDialog open={cmdOpen} onOpenChange={(o) => { setCmdOpen(o); if (!o) setCmdQuery('') }}>
        <CommandInput placeholder='搜群 / 人 / 消息…' value={cmdQuery} onValueChange={setCmdQuery} />
        <CommandList>
          <CommandEmpty>{cmdLoading ? '搜索中…' : cmdErr || '没有匹配结果'}</CommandEmpty>
          {cmdQuery.trim() && cmdErr && (cmdResults.chats.length + cmdResults.members.length + cmdResults.messages.length) > 0 && (
            <div className='px-3 py-2 text-xs text-amber-600 dark:text-amber-400'>{cmdErr}</div>
          )}
          {cmdResults.chats.length > 0 && (
            <CommandGroup heading='群与会话'>
              {cmdResults.chats.map((c: any) => (
                <CommandItem key={'chat-' + c.chat_id} value={`${cmdQuery.trim()} chat ${c.chat_id}`}
                  onSelect={() => jumpToChat(String(c.chat_id), c.kind === 'private' ? 'private' : 'group')}>
                  <QQAvatar id={c.chat_id} name={c.name} group={c.kind !== 'private'} className='size-7' />
                  <span className='min-w-0 flex-1'>
                    <span className='block truncate'>{c.name || c.chat_id}</span>
                    <span className='block truncate text-xs text-muted-foreground'>
                      {c.kind === 'private' ? '私聊' : '群聊'} {c.chat_id}{c.preview ? ` · ${c.preview}` : ''}
                    </span>
                  </span>
                </CommandItem>
              ))}
            </CommandGroup>
          )}
          {cmdResults.members.length > 0 && (
            <CommandGroup heading='人'>
              {cmdResults.members.map((m: any, i: number) => {
                const uid = String(m.user_id || m.id || m.sender_id || '')
                const name = m.name || m.nickname || m.remark || (Array.isArray(m.aliases) ? m.aliases[0] : '') || uid
                return (
                  <CommandItem key={'member-' + uid + '-' + i} value={`${cmdQuery.trim()} member ${uid} ${i}`}
                    onSelect={() => jumpToMember(m)}>
                    <QQAvatar id={uid} name={name} className='size-7' />
                    <span className='min-w-0 flex-1'>
                      <span className='block truncate'>{name}</span>
                      <span className='block truncate text-xs text-muted-foreground'>
                        QQ {uid}{m.messages ? ` · ${m.messages} 条消息` : ''}{m.last_seen ? ` · 最近 ${m.last_seen}` : ''}
                      </span>
                    </span>
                  </CommandItem>
                )
              })}
            </CommandGroup>
          )}
          {cmdResults.messages.length > 0 && (
            <CommandGroup heading='消息'>
              {cmdResults.messages.map((m: any, i: number) => {
                const kind = (m.kind_key === 'ChatPrivate' || m.kind_key === 'ChatDirect') ? 'private' : 'group'
                return (
                  <CommandItem key={'msg-' + (m.id ?? i)} value={`${cmdQuery.trim()} message ${m.id ?? i}`}
                    onSelect={() => jumpToChat(String(m.chat_id || ''), kind as 'group' | 'private')}>
                    <MessagesSquare className='size-4 shrink-0' />
                    <span className='min-w-0 flex-1'>
                      <span className='block truncate'>{String(m.body_text || m.content || m.text || '（无文本）')}</span>
                      <span className='block truncate text-xs text-muted-foreground'>
                        {m.sender_username || m.sender_name || m.sender_id || ''} · {kind === 'private' ? '私聊' : '群聊'} {m.chat_id} · {String(m.recorded_at || '').slice(0, 16)}
                      </span>
                    </span>
                  </CommandItem>
                )
              })}
            </CommandGroup>
          )}
          {NAV.map((g) => (
            <CommandGroup key={g.label} heading={g.label}>
              {g.items.map((it) => {
                const Icon = it.icon
                return (
                  <CommandItem key={it.key} value={it.title + ' ' + it.key} onSelect={() => { setCmdOpen(false); go(it.key) }}>
                    <Icon className='size-4' /><span>{it.title}</span>
                    {badgeFor(it.key) > 0 && <span className='ml-auto rounded-full bg-rose-500 px-1.5 text-[10px] leading-4 font-bold text-white'>{badgeFor(it.key)}</span>}
                  </CommandItem>
                )
              })}
            </CommandGroup>
          ))}
          <CommandGroup heading='快捷直达'>
            {CMD_SUB_ITEMS.map((it) => {
              const Icon = it.icon
              return (
                <CommandItem key={it.key} value={it.title + ' ' + it.key} onSelect={() => { setCmdOpen(false); go(it.key) }}>
                  <Icon className='size-4' /><span>{it.title}</span>
                </CommandItem>
              )
            })}
            <CommandItem value='操作留痕 audit' onSelect={() => { setCmdOpen(false); setAuditOpen(true) }}>
              <ScrollText className='size-4' /><span>后台操作留痕</span>
            </CommandItem>
          </CommandGroup>
        </CommandList>
      </CommandDialog>

      {/* 确认框 */}
      <AlertDialog open={!!confirmReq} onOpenChange={(o) => { if (!o && confirmReq) { confirmReq.resolve(false); setConfirmReq(null) } }}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>{confirmReq?.title}</AlertDialogTitle>
            {confirmReq?.desc ? <AlertDialogDescription className='whitespace-pre-line'>{confirmReq.desc}</AlertDialogDescription> : null}
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel onClick={() => { confirmReq?.resolve(false); setConfirmReq(null) }}>取消</AlertDialogCancel>
            <AlertDialogAction className={confirmReq?.danger ? 'bg-destructive text-white hover:bg-destructive/90' : ''}
              onClick={() => { confirmReq?.resolve(true); setConfirmReq(null) }}>确认</AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>

      <UpdateChecker />
      <Toaster position='bottom-right' theme={dark ? 'dark' : 'light'} richColors closeButton />
    </div>
  )
}
