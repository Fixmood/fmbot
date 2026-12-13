import { useCallback, useEffect, useMemo, useState } from 'react'
import { toast } from 'sonner'
import {
  Activity, ArrowRight, Bot, CheckCircle2, Clock, Cpu, Lightbulb, Play, Plus, RefreshCw,
  Search, ShieldAlert, Sparkles, Terminal, Wrench, XCircle, Zap,
} from 'lucide-react'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { Input } from '@/components/ui/input'
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select'
import { Sheet, SheetContent, SheetDescription, SheetHeader, SheetTitle } from '@/components/ui/sheet'
import { Switch } from '@/components/ui/switch'
import { Textarea } from '@/components/ui/textarea'
import { Tabs, TabsContent, TabsList, TabsTrigger } from '@/components/ui/tabs'
import { cn } from '@/lib/utils'
import { copyText, decodeEntities, fmGet, fmPost, fmtMs, fmtNum, fmtTime, isImeEnter, relTime } from '@/lib/fm-api'
import { confirmAsk, Empty, ErrorState, PageHeader, PageSkeleton, RefreshStamp, useAutoRefresh } from './app'

type BuiltinSkill = {
  name: string
  description: string
  category?: string
  owner_only?: boolean
  enabled?: boolean
  calls?: number
  ok_calls?: number
  fail_calls?: number
  success_rate?: number | null
  last_call_at?: number | null
  avg_ms?: number | null
  recent_calls?: { ok: boolean; duration_ms?: number; error?: string; source?: string; created_at?: number }[]
  parameters?: any
  custom?: boolean
  version?: number
  author?: string
}

// 异常判定：样本>=10、成功率<50%、且最近一次调用在24h内失败，才算当前异常。
// 历史低成功率/小样本只展示数字，不整卡标红。
function skillAbnormal(s: BuiltinSkill): boolean {
  if (s.enabled === false) return false
  if ((s.calls || 0) < 10 || s.success_rate == null || s.success_rate >= 50) return false
  const last = s.recent_calls?.[0]
  if (last && last.ok) return false
  const lastAt = s.last_call_at || 0
  return !!lastAt && Date.now() / 1000 - lastAt < 86400
}
function skillLastError(s: BuiltinSkill): string {
  const f = (s.recent_calls || []).find((c) => !c.ok && c.error)
  return f ? String(f.error).slice(0, 80) : ''
}
function skillLastFailure(s: BuiltinSkill) {
  return (s.recent_calls || []).find((c) => !c.ok) || null
}
// B组：盯梢到期推算（与后端 api_v2.watch_summary 同口径，供概览/盯梢页共用字段）
type GoalLike = { id: string; title: string; instruction: string; status: string; interval_min: number; last_result?: string; last_run_at?: number; created_at?: number }
function goalNextRun(g: GoalLike): number | null {
  const base = g.last_run_at || g.created_at
  return base ? base + (g.interval_min || 60) * 60 : null
}
function fmtDue(g: GoalLike): { text: string; level: 'overdue' | 'soon' | 'ok' | 'none' } {
  if (g.status !== 'active') return { text: g.status === 'paused' ? '已暂停，不巡检' : '已结束', level: 'none' }
  const next = goalNextRun(g)
  if (!next) return { text: '未巡检过，下次心跳到期', level: 'soon' }
  const diff = Math.round(next - Date.now() / 1000)
  const abs = Math.abs(diff)
  const span = abs >= 86400 ? `${Math.round(abs / 86400)} 天` : abs >= 3600 ? `${(abs / 3600).toFixed(1)} 小时` : `${Math.max(1, Math.round(abs / 60))} 分钟`
  if (diff < 0) return { text: `已到期 ${span}未巡检（应于 ${fmtTime(next)}）`, level: 'overdue' }
  if (diff <= 1800) return { text: `${span}后到期（${fmtTime(next)}）`, level: 'soon' }
  return { text: `下次巡检 ${fmtTime(next)}（${span}后）`, level: 'ok' }
}
const DANGEROUS_TRIAL = new Set(['run_shell', 'run_python', 'code_exec', 'forge_skill', 'improve_skill', 'workspace_write', 'send_file', 'relay_message', 'qzone_publish', 'qq_like_max', 'goal_add', 'goal_complete', 'humanlike_mode', 'group_control', 'trigger_manage', 'chat_model_manage', 'project_manage', 'code_git', 'world_go'])
function paramProps(sk: BuiltinSkill): [string, any][] {
  const props = sk.parameters?.properties
  return props && typeof props === 'object' ? Object.entries(props) : []
}

type OverviewData = {
  health?: {
    ok?: boolean
    primary_provider?: string
    agy_model?: string
    codex_model?: string
    deepseek_model?: string
    onebot_enabled?: boolean
    matrix_enabled?: boolean
    matrix_active_rooms?: string[]
  }
  config?: {
    primary_provider?: string
    agy_model?: string
    codex_model?: string
    onebot_enabled?: boolean
    active_users?: string[]
    active_groups?: string[]
    matrix_enabled?: boolean
    matrix_active_rooms?: string[]
    autonomy_interval_sec?: number
  }
  skills?: { name: string; version?: number; description?: string; author?: string; created_at?: number }[]
  builtin_skills?: BuiltinSkill[]
  goals?: GoalLike[]
  approvals?: { id: string; kind: string; title: string; status: string; created_at?: number }[]
  traces?: { id: string; source: string; prompt: string; steps_json?: string; duration_ms?: number; created_at?: number }[]
  reflections?: { id?: string; category?: string; skill_name?: string; lesson: string; created_at?: number }[]
  social_events?: any[]
  social_pending?: number
}
const SOCIAL_LABEL: Record<string, string> = {
  friend_request: '好友申请', group_invite: '入群邀请', group_joined_inactive: '被拉入群待启用',
  group_joined: '已加入群', group_kicked: '被踢出群', group_left: '已退群', group_dismissed: '群解散',
  friend_added: '新好友', friend_deleted: '好友被删',
}
const APPROVAL_LABEL: Record<string, string> = { pending: '待审批', approved: '已批准', rejected: '已拒绝', completed: '已完成', active: '进行中', paused: '已暂停' }

const CAT_BADGE: Record<string, string> = {
  '联网与检索': 'bg-sky-500/12 text-sky-600 dark:text-sky-400',
  '沙箱与自造': 'bg-violet-500/12 text-violet-600 dark:text-violet-400',
  '记忆与聊记': 'bg-emerald-500/12 text-emerald-600 dark:text-emerald-400',
  '盯梢与调度': 'bg-amber-500/12 text-amber-600 dark:text-amber-400',
  'QQ 生态': 'bg-blue-500/12 text-blue-600 dark:text-blue-400',
  '冲浪与足迹': 'bg-pink-500/12 text-pink-600 dark:text-pink-400',
  '创作与多媒体': 'bg-orange-500/12 text-orange-600 dark:text-orange-400',
}

function parseSteps(raw?: any): any[] {
  if (!raw) return []
  if (Array.isArray(raw)) return raw
  try {
    const arr = JSON.parse(raw)
    return Array.isArray(arr) ? arr : []
  } catch {
    return []
  }
}
function traceSteps(t: any): any[] { return parseSteps(t?.steps || t?.steps_json) }

export function FmbotPage() {
  const [data, setData] = useState<OverviewData | null>(null)
  const [loading, setLoading] = useState(true)
  const [loadErr, setLoadErr] = useState('')
  const [refreshAt, setRefreshAt] = useState<number | null>(null)
  const [busy, setBusy] = useState(false)
  const [tab, setTab] = useState('catalog')
  const [detail, setDetail] = useState<BuiltinSkill | null>(null)
  const [toggling, setToggling] = useState('')
  const [statusFilter, setStatusFilter] = useState<'all' | 'enabled' | 'disabled' | 'error' | 'unused'>('all')
  const [sortBy, setSortBy] = useState<'status' | 'recent' | 'calls' | 'name'>('status')
  const [editingGoal, setEditingGoal] = useState<any>(null)

  // 原生工具检索过滤
  const [skillQuery, setSkillQuery] = useState('')
  const [skillCat, setSkillCat] = useState('全部')
  const [onlyOwner, setOnlyOwner] = useState<'all' | 'public' | 'owner'>('all')

  // 推理轨迹选中项
  const [selectedTraceId, setSelectedTraceId] = useState<string>('')

  // 长期盯梢
  const [goalTitle, setGoalTitle] = useState('')
  const [goalInst, setGoalInst] = useState('')
  const [goalMin, setGoalMin] = useState('60')

  // 测试台
  const [askPlat, setAskPlat] = useState<'qq' | 'matrix'>('qq')
  const [askHl, setAskHl] = useState<'auto' | 'true' | 'false'>('auto')
  const [askText, setAskText] = useState('')
  const [askRes, setAskRes] = useState<any>(null)
  const [asking, setAsking] = useState(false)
  // B组：技能试调用（参数表单+结果）
  const [trial, setTrial] = useState<BuiltinSkill | null>(null)
  const [trialVals, setTrialVals] = useState<Record<string, string>>({})
  const [trialRes, setTrialRes] = useState<any>(null)
  const [trialing, setTrialing] = useState(false)
  const [heartbeatRes, setHeartbeatRes] = useState<any>(null)
  const openTrial = (sk: BuiltinSkill) => {
    const init: Record<string, string> = {}
    for (const [k, spec] of paramProps(sk)) {
      if (spec?.default !== undefined) init[k] = typeof spec.default === 'string' ? spec.default : JSON.stringify(spec.default)
      else if (spec?.type === 'boolean') init[k] = 'false'
      else init[k] = ''
    }
    setTrialVals(init); setTrialRes(null); setTrial(sk)
  }
  const runTrial = async () => {
    if (!trial || trialing) return
    const required: string[] = trial.parameters?.required || []
    const args: Record<string, unknown> = {}
    for (const [k, spec] of paramProps(trial)) {
      const raw = (trialVals[k] ?? '').trim()
      if (!raw) {
        if (required.includes(k)) return toast.warning(`请填写必填参数 ${k}`)
        continue
      }
      try {
        if (spec?.type === 'number' || spec?.type === 'integer') {
          const n = Number(raw); if (!Number.isFinite(n)) throw new Error('不是数字')
          args[k] = spec.type === 'integer' ? Math.trunc(n) : n
        } else if (spec?.type === 'boolean') args[k] = raw === 'true'
        else if (spec?.type === 'array' || spec?.type === 'object') args[k] = JSON.parse(raw)
        else args[k] = raw
      } catch { return toast.warning(`参数 ${k} 格式不对（${spec?.type || 'string'}${spec?.type === 'array' || spec?.type === 'object' ? '，需 JSON' : ''}）`) }
    }
    if ((trial.owner_only || DANGEROUS_TRIAL.has(trial.name)) &&
        !(await confirmAsk(`试调用 ${trial.name}？`, `该技能可能产生真实副作用。参数：${JSON.stringify(args)}。确认后将通过测试台真实调用一次。`, true))) return
    setTrialing(true); setTrialRes(null)
    try {
      const r = await fmPost('/api/v2/fmbot/ask', {
        text: `请只调用一次技能 ${trial.name}，参数严格使用 ${JSON.stringify(args)}，然后原样报告该技能的返回结果；不要调用其它技能，不要发到任何群聊。`,
        conv_key: 'admin_studio_test', platform: 'qq', is_owner: true,
      }, 90000)
      setTrialRes({ ...r, _args: args }); await load(false)
    } catch (e: any) { setTrialRes({ ok: false, error: e?.message || '试调用失败', _args: args }) }
    finally { setTrialing(false) }
  }

  const load = useCallback(async (manual = false) => {
    try {
      const res = await fmGet<OverviewData>('/api/v2/fmbot/overview', 15000)
      setData(res || {}); setLoadErr(''); setRefreshAt(Date.now())
      if (manual) toast.success('已刷新能力与运行快照')
    } catch (e: any) {
      setLoadErr(e?.message || '读取技能与盯梢状态失败')
      if (manual) toast.error(e?.message || '读取技能与盯梢状态失败')
    } finally {
      setLoading(false)
    }
  }, [])
  useEffect(() => { load(false) }, [load])
  useAutoRefresh(() => load(false), 60000)

  const toggleSkill = async (sk: BuiltinSkill, enabled: boolean) => {
    if (!enabled && !(await confirmAsk(`禁用技能 ${sk.name}？`, '禁用后模型将看不到该工具、调用会被拒绝；状态落盘，重启不丢。可随时重新启用。', true))) return
    setToggling(sk.name)
    // optimistic
    setData((prev: any) => prev ? { ...prev,
      builtin_skills: (prev.builtin_skills || []).map((x: any) => x.name === sk.name ? { ...x, enabled } : x),
      skills: (prev.skills || []).map((x: any) => x.name === sk.name ? { ...x, enabled } : x) } : prev)
    try {
      await fmPost('/api/v2/fmbot/skills/toggle', { name: sk.name, enabled }, 12000)
      toast.success(enabled ? `已启用 ${sk.name}` : `已禁用 ${sk.name}（重启不丢）`)
      await load(false)
    } catch (e: any) {
      toast.error(e?.message || '开关失败，已回滚')
      await load(false)
    } finally { setToggling('') }
  }
  const decideSocial = async (ev: any, approve: boolean) => {
    const label = SOCIAL_LABEL[ev.kind] || ev.kind
    if (!(await confirmAsk(`${approve ? '批准' : '拒绝'}${label}？`,
      ev.simulated ? '这是模拟事件，不会发送真实请求。' : `将通过 OneBot 真实执行：${ev.group_name || ev.group_id || ev.user_name || ev.user_id || ''}`, !approve))) return
    setBusy(true)
    try {
      await fmPost('/api/v2/social/decide', { id: ev.id, approve }, 20000)
      toast.success(approve ? '已批准' : '已拒绝'); await load(false)
    } catch (e: any) { toast.error(e?.message || '处理失败') } finally { setBusy(false) }
  }

  const runHeartbeat = async () => {
    setBusy(true)
    try {
      const r = await fmPost('/api/v2/fmbot/heartbeat', {}, 60000)
      setHeartbeatRes({ ...r, at: Date.now() })
      toast.success(`心跳巡检完成：检查目标 ${r?.checked ?? 0} 项${r?.notified ? '，已通知主人' : ''}${r?.answer ? '，结果已写入盯梢最近结果' : ''}`)
      await load(false)
    } catch (e: any) {
      toast.error(e?.message || '心跳执行失败')
    } finally {
      setBusy(false)
    }
  }

  const addGoal = async () => {
    if (!goalTitle.trim() || !goalInst.trim()) return toast.warning('请填写目标标题和执行指令')
    const mins = Number(goalMin)
    if (!Number.isFinite(mins) || mins < 5 || mins > 10080) return toast.warning('周期需在 5–10080 分钟之间')
    setBusy(true)
    try {
      await fmPost('/api/v2/fmbot/goals', {
        title: goalTitle.trim(),
        instruction: goalInst.trim(),
        interval_min: Math.max(5, Number(goalMin) || 60),
      }, 10000)
      setGoalTitle('')
      setGoalInst('')
      toast.success('已添加长期盯梢目标')
      await load(false)
    } catch (e: any) {
      toast.error(e?.message || '添加目标失败')
    } finally {
      setBusy(false)
    }
  }

  const completeGoal = async (id: string) => {
    setBusy(true)
    try {
      await fmPost('/api/v2/fmbot/goals/complete', { id }, 10000)
      toast.success('已标记目标完成')
      await load(false)
    } catch (e: any) {
      toast.error(e?.message || '操作失败')
    } finally {
      setBusy(false)
    }
  }

  const saveGoalEdit = async () => {
    if (!editingGoal) return
    if (!String(editingGoal.title || '').trim() || !String(editingGoal.instruction || '').trim()) return toast.warning('标题和指令不能为空')
    const mins = Number(editingGoal.interval_min)
    if (!Number.isFinite(mins) || mins < 5 || mins > 10080) return toast.warning('周期需在 5–10080 分钟之间')
    setBusy(true)
    try {
      await fmPost('/api/v2/fmbot/goals/update', { id: editingGoal.id, title: editingGoal.title.trim(), instruction: editingGoal.instruction.trim(), interval_min: mins, status: editingGoal.status }, 10000)
      toast.success('盯梢已更新'); setEditingGoal(null); await load(false)
    } catch (e: any) { toast.error(e?.message || '更新失败') } finally { setBusy(false) }
  }
  const deleteGoal = async (g: any) => {
    if (!(await confirmAsk(`删除盯梢「${g.title}」？`, '删除后不再巡检，此操作不可恢复。', true))) return
    setBusy(true)
    try { await fmPost('/api/v2/fmbot/goals/delete', { id: g.id }, 10000); toast.success('已删除'); await load(false) }
    catch (e: any) { toast.error(e?.message || '删除失败') } finally { setBusy(false) }
  }
  const decideApproval = async (id: string, approve: boolean) => {
    if (!(await confirmAsk(approve ? '批准该操作？' : '拒绝该操作？', approve ? '批准后将真实执行申请的操作。' : '拒绝后该申请作废。', !approve))) return
    setBusy(true)
    try {
      await fmPost('/api/v2/fmbot/approvals', { id, approve }, 20000)
      toast.success(approve ? '已批准执行' : '已拒绝请求')
      await load(false)
    } catch (e: any) {
      toast.error(e?.message || '审批失败')
    } finally {
      setBusy(false)
    }
  }

  const runAsk = async (overrideText?: string) => {
    const txt = (overrideText ?? askText).trim()
    if (!txt) return toast.warning('请输入测试指令或问题')
    if (overrideText) setAskText(overrideText)
    setAsking(true)
    try {
      const payload: Record<string, unknown> = {
        text: txt,
        conv_key: 'admin_studio_test',
        platform: askPlat,
        is_owner: true,
      }
      if (askHl === 'true') payload.humanlike = true
      if (askHl === 'false') payload.humanlike = false
      const r = await fmPost('/api/v2/fmbot/ask', payload, 90000)
      setAskRes(r)
      await load(false)
    } catch (e: any) {
      setAskRes({ ok: false, error: e?.message || '调用失败' })
    } finally {
      setAsking(false)
    }
  }

  const h = data?.health || {}
  const c = data?.config || {}
  const builtins = data?.builtin_skills || []
  const skills = data?.skills || []
  const goals = data?.goals || []
  const approvals = data?.approvals || []
  const traces = data?.traces || []
  const refs = data?.reflections || []
  const pendingApprovals = approvals.filter((a) => a.status === 'pending')
  const activeGoals = goals.filter((g) => g.status === 'active')

  const allSkills: BuiltinSkill[] = useMemo(() => [
    ...builtins,
    ...skills.map((s: any) => ({ name: s.name, description: s.description || '', category: '自造工具', owner_only: false,
      enabled: s.enabled !== false, calls: s.calls || 0, ok_calls: s.ok_calls || 0, fail_calls: s.fail_calls || 0,
      success_rate: s.success_rate, last_call_at: s.last_call_at, recent_calls: s.recent_calls || [], custom: true, version: s.version, author: s.author })),
  ], [builtins, skills])
  const categories = useMemo(() => {
    const counts = new Map<string, number>()
    allSkills.forEach((b) => {
      const cat = b.category || '其它能力'
      counts.set(cat, (counts.get(cat) || 0) + 1)
    })
    return [['全部', allSkills.length] as const, ...Array.from(counts.entries())]
  }, [allSkills])

  const filteredBuiltins = useMemo(() => {
    const q = skillQuery.trim().toLowerCase()
    const list = allSkills.filter((b) => {
      if (skillCat !== '全部' && (b.category || '其它能力') !== skillCat) return false
      if (onlyOwner === 'public' && b.owner_only) return false
      if (onlyOwner === 'owner' && !b.owner_only) return false
      if (statusFilter === 'enabled' && b.enabled === false) return false
      if (statusFilter === 'disabled' && b.enabled !== false) return false
      if (statusFilter === 'error' && !(b.fail_calls)) return false
      if (statusFilter === 'unused' && (b.calls || 0) > 0) return false
      if (!q) return true
      return b.name.toLowerCase().includes(q) || b.description.toLowerCase().includes(q) || (b.category || '').toLowerCase().includes(q)
    })
    const rank = (b: BuiltinSkill) => (b.enabled === false ? 2 : (skillAbnormal(b) ? 0 : 1))
    return [...list].sort((a, b) =>
      sortBy === 'name' ? a.name.localeCompare(b.name)
      : sortBy === 'calls' ? (b.calls || 0) - (a.calls || 0)
      : sortBy === 'recent' ? (b.last_call_at || 0) - (a.last_call_at || 0)
      : rank(a) - rank(b) || (b.last_call_at || 0) - (a.last_call_at || 0))
  }, [allSkills, skillQuery, skillCat, onlyOwner, statusFilter, sortBy])

  const activeTrace = useMemo(() => {
    if (!traces.length) return null
    return traces.find((t) => t.id === selectedTraceId) || traces[0]
  }, [traces, selectedTraceId])

  if (loading && !data) return <PageSkeleton variant='overview' />
  if (!data && loadErr) return <ErrorState message={loadErr} onRetry={() => load(true)} />

  const provider = h.primary_provider || c.primary_provider || 'agy'
  const activeModelName =
    provider === 'codex'
      ? h.codex_model || c.codex_model || 'gpt-6.2-sol'
      : h.agy_model || c.agy_model || 'gemini-4-hydrogen-medium'
  const intervalMin = Math.max(1, Math.round((c.autonomy_interval_sec || 900) / 60))

  return (
    <div className='space-y-5'>
      <PageHeader
        title='技能与盯梢'
        desc='Agent 全量能力目录、自主推理调用轨迹、定时盯梢目标与沙盒对话测试'
        actions={
          <>
            <Button variant='outline' size='sm' onClick={() => setTab('playground')}>
              <Play className='mr-1.5 size-3.5' /> 去测试台
            </Button>
            <RefreshStamp at={refreshAt} />
            <Button variant='outline' size='sm' onClick={runHeartbeat} disabled={busy}>
              <Zap className='mr-1.5 size-3.5' /> {busy ? '巡检中…' : '立即巡检'}
            </Button>
            <Button size='sm' onClick={() => load(true)} disabled={busy}>
              <RefreshCw className='mr-1.5 size-3.5' /> 刷新
            </Button>
          </>
        }
      />

      {/* 紧凑单行状态条（取代原有 4 张大片留白卡片） */}
      <Card>
        <CardContent className='flex flex-wrap items-center justify-between gap-4 py-3.5'>
          <div className='flex flex-wrap items-center gap-x-5 gap-y-2 text-xs'>
            <div className='flex items-center gap-2'>
              <span className={cn('size-2 rounded-full', h.ok ? 'bg-emerald-500 animate-pulse' : 'bg-rose-500')} />
              <span className='font-semibold text-foreground'>{h.ok ? 'FMBot 在线' : '离线'}</span>
              <Badge variant='secondary' className='font-mono text-[11px]'>{provider} · {activeModelName}</Badge>
            </div>
            <div className='flex items-center gap-1.5 text-muted-foreground'>
              <Bot className='size-3.5 text-primary/80' />
              <span>通道</span>
              <span className='font-semibold text-foreground tabular-nums'>
                {(c.active_users || []).length} 私 · {(c.active_groups || []).length} 群 · {(c.matrix_active_rooms || []).length} MX
              </span>
            </div>
            <div className='flex items-center gap-1.5 text-muted-foreground'>
              <Wrench className='size-3.5 text-primary/80' />
              <span>技能</span>
              <span className='font-semibold text-foreground tabular-nums'>{builtins.length} 原生 · {skills.length} 自造 · 禁用 {allSkills.filter((x) => x.enabled === false).length}</span>
            </div>
            <div className='flex items-center gap-1.5 text-muted-foreground'>
              <Clock className='size-3.5 text-primary/80' />
              <span>盯梢 / 审批</span>
              <span className='font-semibold text-foreground tabular-nums'>{activeGoals.length} / {pendingApprovals.length}</span>
              <span className='text-[11px]'>（每 {intervalMin} 分钟巡检）</span>
            </div>
          </div>
          {(pendingApprovals.length + (data?.social_pending || 0)) > 0 && (
            <Button size='sm' variant='destructive' className='h-7 text-xs' onClick={() => setTab('goals')}>
              <ShieldAlert className='mr-1 size-3.5' /> 处理 {pendingApprovals.length + (data?.social_pending || 0)} 项待审批
            </Button>
          )}
        </CardContent>
      </Card>

      {/* 核心选项卡 */}
      <Tabs value={tab} onValueChange={setTab}>
        <TabsList className='h-auto flex-wrap gap-1 p-1'>
          <TabsTrigger value='catalog' className='gap-1.5 px-3 py-1.5'>
            <Sparkles className='size-3.5' /> 能力全景{builtins.length + skills.length ? ` (${builtins.length + skills.length})` : ''}
          </TabsTrigger>
          <TabsTrigger value='traces' className='gap-1.5 px-3 py-1.5'>
            <Terminal className='size-3.5' /> 推理轨迹{traces.length ? ` (${traces.length})` : ''}
          </TabsTrigger>
          <TabsTrigger value='goals' className='gap-1.5 px-3 py-1.5'>
            <Activity className='size-3.5' /> 盯梢与审批{activeGoals.length + pendingApprovals.length ? ` (${activeGoals.length + pendingApprovals.length})` : ''}
          </TabsTrigger>
          <TabsTrigger value='playground' className='gap-1.5 px-3 py-1.5'>
            <Cpu className='size-3.5' /> 对话测试台
          </TabsTrigger>
        </TabsList>

        {/* Tab 1: 能力全景（原生 38 工具目录 + 自造工具 + 进化经验） */}
        <TabsContent value='catalog' className='mt-4 space-y-5'>
          <Card>
            <CardHeader className='pb-3'>
              <div className='flex flex-wrap items-center justify-between gap-3'>
                <div>
                  <CardTitle className='text-base'>技能与工具矩阵（{filteredBuiltins.length} / {allSkills.length}）</CardTitle>
                  <CardDescription>开关真实生效（模型可见性+调用拦截，落盘重启不丢）；调用统计来自真实轨迹，无数据显未调用</CardDescription>
                </div>
                <div className='flex flex-wrap items-center gap-2'>
                  <div className='relative w-full min-w-0 sm:w-52 sm:shrink-0'>
                    <Search className='absolute left-2.5 top-2.5 size-3.5 text-muted-foreground' />
                    <Input
                      className='h-8 pl-8 pr-7 text-xs'
                      placeholder='搜工具名 / 用途…'
                      value={skillQuery}
                      onChange={(e) => setSkillQuery(e.target.value)}
                      onKeyDown={(e) => { if (e.key === 'Escape') setSkillQuery('') }}
                    />
                    {skillQuery && <button type='button' aria-label='清除搜索' className='absolute right-2 top-1.5 text-muted-foreground' onClick={() => setSkillQuery('')}>×</button>}
                  </div>
                  <Select value={statusFilter} onValueChange={(v: any) => setStatusFilter(v)}>
                    <SelectTrigger className='h-8 w-28 text-xs'><SelectValue /></SelectTrigger>
                    <SelectContent>
                      <SelectItem value='all'>全部状态</SelectItem>
                      <SelectItem value='enabled'>已启用</SelectItem>
                      <SelectItem value='disabled'>已禁用</SelectItem>
                      <SelectItem value='error'>有失败</SelectItem>
                      <SelectItem value='unused'>未调用</SelectItem>
                    </SelectContent>
                  </Select>
                  <Select value={sortBy} onValueChange={(v: any) => setSortBy(v)}>
                    <SelectTrigger className='h-8 w-28 text-xs'><SelectValue /></SelectTrigger>
                    <SelectContent>
                      <SelectItem value='status'>异常优先</SelectItem>
                      <SelectItem value='recent'>最近调用</SelectItem>
                      <SelectItem value='calls'>调用次数</SelectItem>
                      <SelectItem value='name'>名称</SelectItem>
                    </SelectContent>
                  </Select>
                  <Select value={onlyOwner} onValueChange={(v: any) => setOnlyOwner(v)}>
                    <SelectTrigger className='h-8 w-28 text-xs'><SelectValue /></SelectTrigger>
                    <SelectContent>
                      <SelectItem value='all'>全部权限</SelectItem>
                      <SelectItem value='public'>全员可用</SelectItem>
                      <SelectItem value='owner'>仅主人</SelectItem>
                    </SelectContent>
                  </Select>
                </div>
              </div>
              <div className='mt-3 flex flex-wrap gap-1.5'>
                {categories.map(([cat, count]) => (
                  <button
                    key={cat}
                    type='button'
                    onClick={() => setSkillCat(cat)}
                    className={cn(
                      'rounded-full border px-2.5 py-1 text-xs font-medium transition-colors',
                      skillCat === cat
                        ? 'border-primary bg-primary text-primary-foreground'
                        : 'border-border/70 bg-muted/40 text-muted-foreground hover:bg-muted hover:text-foreground',
                    )}
                  >
                    {cat} ({count})
                  </button>
                ))}
              </div>
            </CardHeader>
            <CardContent>
              {filteredBuiltins.length ? (
                <div className='grid gap-3 md:grid-cols-2 xl:grid-cols-3'>
                  {filteredBuiltins.map((s) => {
                    const abnormal = skillAbnormal(s)
                    const lastFail = skillLastFailure(s)
                    const lastErr = lastFail ? (String(lastFail.error || '失败（无错误信息）')) : ''
                    return (
                    <div key={s.name} className={cn('group flex flex-col justify-between rounded-xl border bg-card p-3.5 transition-colors',
                      abnormal ? 'border-rose-500/40' : 'border-border/70 hover:border-primary/40',
                      s.enabled === false && 'opacity-60')}>
                      <div>
                        <div className='flex items-center justify-between gap-2'>
                          <button type='button' className='min-w-0 truncate text-left font-mono text-xs font-semibold text-foreground hover:text-primary' onClick={() => setDetail(s)} title='查看详情与最近调用'>{s.name}</button>
                          <div className='flex shrink-0 items-center gap-1.5'>
                            {abnormal && <Badge variant='outline' className='h-5 border-rose-500/40 px-1.5 text-[10px] text-rose-600 dark:text-rose-400'>需关注</Badge>}
                            {s.custom && <Badge variant='outline' className='h-5 px-1.5 text-[10px]'>自造 v{s.version || 1}</Badge>}
                            <Badge variant='outline' className={cn('h-5 px-1.5 text-[10px]', s.owner_only ? 'border-amber-500/40 text-amber-600 dark:text-amber-400' : 'text-muted-foreground')}>{s.owner_only ? '仅主人' : '全员'}</Badge>
                            <Switch checked={s.enabled !== false} disabled={toggling === s.name}
                              onCheckedChange={(v) => toggleSkill(s, v)} aria-label={`${s.name} 启用开关`} />
                          </div>
                        </div>
                        <div className='mt-2 flex flex-wrap items-center gap-x-3 gap-y-1 text-[11px] tabular-nums'>
                          {(s.calls || 0) > 0 ? (<>
                            <span className='font-medium text-foreground'>{fmtNum(s.calls)} 次调用</span>
                            <span className={cn(abnormal ? 'font-semibold text-rose-500' : (s.calls || 0) >= 10 && s.success_rate != null && s.success_rate < 80 ? 'text-amber-600 dark:text-amber-400' : 'text-muted-foreground')}>成功率 {s.success_rate ?? '—'}%</span>
                            <span className='text-muted-foreground'>最近 {relTime(s.last_call_at)}</span>
                          </>) : <span className='text-muted-foreground'>未调用</span>}
                          {s.enabled === false && <span className='font-medium text-muted-foreground'>已禁用</span>}
                        </div>
                        {(s.fail_calls || 0) > 0 && lastErr && <button type='button' onClick={() => setDetail(s)} className='mt-1 block max-w-full truncate text-left text-[11px] text-rose-500 hover:underline' title={`${lastErr}${lastFail?.created_at ? ' · ' + fmtTime(lastFail.created_at) : ''}`}>最近失败{lastFail?.created_at ? ` ${relTime(lastFail.created_at)}` : ''}：{lastErr.slice(0, 80)}</button>}
                        <p className='mt-1.5 line-clamp-2 text-[11px] leading-relaxed text-muted-foreground/80'>{decodeEntities(s.description)}</p>
                      </div>
                      <div className='mt-3 flex items-center justify-between pt-1'>
                        <span className={cn('rounded-md px-2 py-0.5 text-[10px] font-medium', CAT_BADGE[s.category || ''] || 'bg-muted text-muted-foreground')}>{s.category || '其它能力'}</span>
                        <span className='flex items-center gap-2'>
                          <button type='button' onClick={() => setDetail(s)} className='text-[11px] font-medium text-muted-foreground hover:text-foreground'>详情</button>
                          <button type='button' disabled={s.enabled === false}
                            onClick={() => openTrial(s)}
                            className='inline-flex items-center gap-0.5 text-[11px] font-medium text-primary disabled:opacity-40'>
                            试调用 <ArrowRight className='size-3' />
                          </button>
                        </span>
                      </div>
                    </div>)})}
                </div>
              ) : (
                <Empty>未找到匹配的技能。<button type='button' className='ml-1 underline' onClick={() => { setSkillQuery(''); setSkillCat('全部'); setStatusFilter('all'); setOnlyOwner('all') }}>清除全部筛选</button></Empty>
              )}
            </CardContent>
          </Card>

          {/* 底部双列等高卡片：自造工具 & 进化经验 */}
          <div className='grid gap-4 lg:grid-cols-2'>
            <Card className='flex flex-col'>
              <CardHeader className='flex flex-row items-center justify-between pb-3'>
                <div>
                  <CardTitle className='flex items-center gap-2 text-base'>
                    <Wrench className='size-4 text-primary' /> 自造工具库（SkillForge · {skills.length}）
                  </CardTitle>
                  <CardDescription>Agent 现场编写、沙箱验通后热挂载的自定义工具</CardDescription>
                </div>
                <Button variant='ghost' size='sm' className='h-7 text-xs' onClick={() => { setAskText('帮我用 forge_skill 写一个小工具：'); setTab('playground') }}>
                  去打造 <ArrowRight className='ml-1 size-3' />
                </Button>
              </CardHeader>
              <CardContent className='flex-1'>
                {skills.length ? (
                  <div className='space-y-2.5'>
                    {skills.map((s) => (
                      <div key={s.name} className='flex items-start justify-between gap-3 rounded-lg border bg-muted/20 p-3'>
                        <div className='min-w-0'>
                          <div className='flex items-center gap-2'>
                            <span className='font-mono text-xs font-semibold'>{s.name}</span>
                            <Badge variant='outline' className='h-4 px-1.5 text-[10px]'>v{s.version || 1}</Badge>
                          </div>
                          <p className='mt-1 text-xs text-muted-foreground'>{s.description}</p>
                        </div>
                        <span className='flex shrink-0 items-center gap-2'><span className='font-mono text-[11px] text-muted-foreground'>{s.author || 'agent'}</span>
                        <Switch checked={(s as any).enabled !== false} disabled={toggling === s.name} aria-label={`${s.name} 启用开关`}
                          onCheckedChange={(v) => toggleSkill({ name: s.name, description: s.description || '' } as any, v)} /></span>
                      </div>
                    ))}
                  </div>
                ) : (
                  <div className='flex h-full min-h-24 items-center justify-between gap-4 rounded-xl border border-dashed bg-muted/15 px-4 py-3'>
                    <div className='text-xs leading-relaxed text-muted-foreground'>
                      尚未沉淀自定义工具。可在 QQ 或测试台直接对 FM 说「帮我写个工具以后自动做某件事」，验收后会自动收录到这里。
                    </div>
                  </div>
                )}
              </CardContent>
            </Card>

            <Card className='flex flex-col'>
              <CardHeader className='pb-3'>
                <CardTitle className='flex items-center gap-2 text-base'>
                  <Lightbulb className='size-4 text-amber-500' /> 自我改进经验池（Self-Improve · {refs.length}）
                </CardTitle>
                <CardDescription>工具修复、避坑与用户纠偏沉淀（推理时自动注入上下文）</CardDescription>
              </CardHeader>
              <CardContent className='flex-1'>
                {refs.length ? (
                  <div className='space-y-2.5'>
                    {[...refs].reverse().slice(0, 8).map((r, idx) => (
                      <div key={r.id || idx} className='rounded-lg border bg-muted/20 p-3 text-xs'>
                        <div className='mb-1 flex items-center gap-2'>
                          <Badge variant='secondary' className='text-[10px]'>{r.category || 'workflow'}</Badge>
                          {r.skill_name ? <span className='font-mono text-muted-foreground'>{r.skill_name}</span> : null}
                        </div>
                        <p className='leading-relaxed text-foreground'>{r.lesson}</p>
                      </div>
                    ))}
                  </div>
                ) : (
                  <div className='flex h-full min-h-24 items-center justify-between gap-4 rounded-xl border border-dashed bg-muted/15 px-4 py-3'>
                    <div className='text-xs leading-relaxed text-muted-foreground'>
                      暂无经验沉淀记录。当 FM 自修报错工具或收到你的规则纠正并确认有效时，会自动写下结构化避坑规则。
                    </div>
                  </div>
                )}
              </CardContent>
            </Card>
          </div>
        </TabsContent>

        {/* Tab 2: 推理轨迹（左列表 + 右完整工具链详情） */}
        <TabsContent value='traces' className='mt-4'>
          {traces.length ? (
            <div className='grid gap-4 lg:grid-cols-12'>
              <Card className='lg:col-span-5'>
                <CardHeader className='pb-2'>
                  <CardTitle className='text-base'>最近推理记录（{traces.length}）</CardTitle>
                  <CardDescription>点击任意条目查看完整工具调用链</CardDescription>
                </CardHeader>
                <CardContent className='max-h-[600px] space-y-1.5 overflow-y-auto pr-2'>
                  {traces.map((t) => {
                    const steps = traceSteps(t)
                    const tools = steps.filter((s) => s.tool || s.name).map((s) => s.tool || s.name)
                    const isSel = activeTrace?.id === t.id
                    return (
                      <button
                        key={t.id}
                        type='button'
                        onClick={() => setSelectedTraceId(t.id)}
                        className={cn(
                          'w-full rounded-xl border p-3 text-left transition-all',
                          isSel
                            ? 'border-primary bg-primary/[0.06] shadow-2xs'
                            : 'border-border/60 hover:border-border hover:bg-muted/35',
                        )}
                      >
                        <div className='flex items-center justify-between gap-2 text-[11px]'>
                          <div className='flex items-center gap-1.5'>
                            <Badge variant='outline' className='h-4 px-1.5 text-[10px] uppercase'>{t.source || 'qq'}</Badge>
                            <span className='font-mono text-muted-foreground'>{fmtTime(t.created_at).slice(6)}</span>
                          </div>
                          <span className='font-mono text-muted-foreground'>{fmtMs(t.duration_ms || 0)}</span>
                        </div>
                        <div className='mt-1.5 line-clamp-2 text-xs font-medium text-foreground'>{t.prompt || '(空)'}</div>
                        <div className='mt-2 flex flex-wrap gap-1'>
                          {tools.length ? (
                            tools.slice(0, 4).map((tn, i) => (
                              <span key={i} className='rounded bg-muted px-1.5 py-0.5 font-mono text-[10px] text-muted-foreground'>{tn}</span>
                            ))
                          ) : (
                            <span className='text-[10px] text-muted-foreground/70'>直接回复（未调工具）</span>
                          )}
                          {tools.length > 4 && <span className='text-[10px] text-muted-foreground'>+{tools.length - 4}</span>}
                        </div>
                      </button>
                    )
                  })}
                </CardContent>
              </Card>

              <Card className='lg:col-span-7'>
                <CardHeader className='pb-3'>
                  <div className='flex flex-wrap items-center justify-between gap-2'>
                    <CardTitle className='text-base'>调用链详情</CardTitle>
                    {activeTrace && (
                      <div className='flex items-center gap-2 font-mono text-xs text-muted-foreground'>
                        <Badge variant='secondary'>{activeTrace.source}</Badge>
                        <span>{fmtTime(activeTrace.created_at)}</span>
                        <span>· {fmtMs(activeTrace.duration_ms || 0)}</span>
                      </div>
                    )}
                  </div>
                </CardHeader>
                <CardContent className='max-h-[600px] space-y-4 overflow-y-auto'>
                  {activeTrace ? (
                    <>
                      <div className='rounded-xl border bg-muted/30 p-3.5'>
                        <div className='text-[11px] font-medium text-muted-foreground'>输入提示 / 对话上下文</div>
                        <p className='mt-1 whitespace-pre-wrap break-words text-xs leading-relaxed text-foreground'>{activeTrace.prompt}</p>
                      </div>
                      <div className='space-y-2.5'>
                        <div className='text-xs font-semibold text-muted-foreground'>工具执行流水线</div>
                        {(() => {
                          const steps = traceSteps(activeTrace)
                          if (!steps.length) return <Empty>本次对话未调用外部工具，由模型直接作答</Empty>
                          return steps.map((st, idx) => (
                            <div key={idx} className='rounded-xl border border-border/80 bg-card p-3 text-xs'>
                              <div className='flex items-center justify-between gap-2'>
                                <div className='flex items-center gap-2'>
                                  <span className='flex size-5 items-center justify-center rounded-full bg-primary/12 font-mono text-[10px] font-bold text-primary'>{idx + 1}</span>
                                  <span className='font-mono font-semibold text-foreground'>{st.tool || st.name || 'step'}</span>
                                </div>
                                {st.ok !== undefined && (
                                  <Badge variant={st.ok ? 'default' : 'destructive'} className='h-4 px-1.5 text-[10px]'>
                                    {st.ok ? '成功' : '失败'}
                                  </Badge>
                                )}
                              </div>
                              {st.args && (
                                <pre className='mt-2 max-h-32 overflow-auto rounded-md bg-muted/50 p-2 font-mono text-[11px] text-muted-foreground'>
                                  {typeof st.args === 'string' ? st.args : JSON.stringify(st.args, null, 2)}
                                </pre>
                              )}
                              {(st.result_preview || st.result || st.error) && (
                                <div className='mt-2 rounded-md border border-border/50 bg-background p-2 font-mono text-[11px] text-foreground/85 break-all'>
                                  {String(st.result_preview || st.result || st.error)}
                                </div>
                              )}
                            </div>
                          ))
                        })()}
                      </div>
                    </>
                  ) : <Empty>暂无推理详情</Empty>}
                </CardContent>
              </Card>
            </div>
          ) : (
            <Empty>暂无推理轨迹记录，在群里 @FM 提问或去对话测试台运行一次即可生成</Empty>
          )}
        </TabsContent>

        {/* Tab 3: 盯梢与审批（合并原本两个经常为空的独立 Tab） */}
        <TabsContent value='goals' className='mt-4 grid gap-4 lg:grid-cols-12'>
          <Card className='lg:col-span-7'>
            <CardHeader className='pb-3'>
              <CardTitle className='text-base'>后台长期盯梢目标（{activeGoals.length} 进行中）</CardTitle>
              <CardDescription>Agent 自主心跳按周期巡检执行，发现关键变化时主动通知主人</CardDescription>
            </CardHeader>
            <CardContent className='space-y-4'>
              <div className='space-y-2 rounded-xl border bg-muted/20 p-3'>
                <div className='flex flex-wrap gap-2'>
                  <Input className='h-8 w-full min-w-0 text-xs sm:w-44' value={goalTitle} onChange={(e) => setGoalTitle(e.target.value)} placeholder='目标标题' />
                  <Input className='h-8 min-w-0 flex-1 text-xs sm:min-w-48' value={goalInst} onChange={(e) => setGoalInst(e.target.value)} placeholder='巡检指令' />
                </div>
                <div className='flex flex-wrap items-center justify-between gap-2 pt-1'>
                  <div className='flex items-center gap-1.5 text-xs text-muted-foreground'>
                    <span>周期(分)：</span>
                    {['15', '60', '360', '1440'].map((m) => (
                      <button
                        key={m}
                        type='button'
                        onClick={() => setGoalMin(m)}
                        className={cn(
                          'rounded border px-2 py-0.5 text-[11px]',
                          goalMin === m ? 'border-primary bg-primary/10 font-semibold text-primary' : 'border-border/60 hover:bg-muted',
                        )}
                      >
                        {m === '60' ? '1h' : m === '360' ? '6h' : m === '1440' ? '24h' : m + 'm'}
                      </button>
                    ))}
                    <Input className='h-7 w-16 text-xs' type='number' value={goalMin} onChange={(e) => setGoalMin(e.target.value)} />
                  </div>
                  <Button size='sm' className='h-7 text-xs' onClick={addGoal} disabled={busy}>
                    <Plus className='mr-1 size-3.5' /> 添加目标
                  </Button>
                </div>
              </div>

              {(() => {
                const alerts = goals.filter((g) => ['overdue', 'soon'].includes(fmtDue(g).level))
                return alerts.length ? (
                  <div className='rounded-xl border border-amber-500/40 bg-amber-500/10 p-3 text-xs'>
                    <div className='font-semibold text-amber-700 dark:text-amber-400'>到期提醒（{alerts.length}）</div>
                    {alerts.map((g) => <div key={g.id} className='mt-1 flex flex-wrap justify-between gap-2'><span>{g.title}</span><span className={fmtDue(g).level === 'overdue' ? 'font-medium text-rose-500' : 'text-muted-foreground'}>{fmtDue(g).text}</span></div>)}
                  </div>
                ) : null
              })()}
              {heartbeatRes && (
                <div className='rounded-xl border bg-muted/20 p-3 text-xs'>
                  <div className='font-semibold'>最近一次巡检执行结果 <span className='font-normal text-muted-foreground'>{relTime(heartbeatRes.at / 1000)} · 检查 {heartbeatRes.checked ?? 0} 项{heartbeatRes.notified ? ' · 已通知主人' : ''}</span></div>
                  {heartbeatRes.answer && <p className='mt-1 whitespace-pre-wrap break-words text-muted-foreground'>{String(heartbeatRes.answer).slice(0, 800)}</p>}
                </div>
              )}
              <div className='space-y-2'>
                {goals.length ? [...goals].sort((a, b) => (goalNextRun(a) ?? Infinity) - (goalNextRun(b) ?? Infinity)).map((g) => (
                  <div key={g.id} className='flex items-start justify-between gap-3 rounded-xl border p-3'>
                    <div className='min-w-0'>
                      <div className='flex items-center gap-2'>
                        <span className='text-sm font-medium'>{g.title}</span>
                        <Badge variant={g.status === 'active' ? 'default' : 'secondary'} className='h-4 px-1.5 text-[10px]'>
                          {g.status === 'active' ? `进行中 · ${g.interval_min}m` : g.status === 'paused' ? `已暂停 · ${g.interval_min}m` : '已结束'}
                        </Badge>
                      </div>
                      <p className='mt-1 text-xs text-muted-foreground'>{g.instruction}</p>
                      <p className='mt-1 text-[11px] text-muted-foreground'>上次巡检 {g.last_run_at ? `${fmtTime(g.last_run_at)}（${relTime(g.last_run_at)}）` : '未巡检'} · 创建 {relTime(g.created_at)}</p>
                      <p className={cn('mt-0.5 text-[11px]', fmtDue(g).level === 'overdue' ? 'font-medium text-rose-500' : fmtDue(g).level === 'soon' ? 'font-medium text-amber-600 dark:text-amber-400' : 'text-muted-foreground')}>{fmtDue(g).text}</p>
                      {g.last_result ? <details className='mt-1.5 rounded bg-muted/40 px-2 py-1 text-[11px] text-muted-foreground'><summary className='cursor-pointer'>最近执行结果</summary><p className='mt-1 whitespace-pre-wrap break-words'>{g.last_result}</p></details> : <p className='mt-1.5 text-[11px] text-muted-foreground'>暂无执行结果（巡检后写入）</p>}
                      {editingGoal?.id === g.id && (
                        <div className='mt-2 space-y-2 rounded-lg border bg-muted/20 p-2'>
                          <Input className='h-8 text-xs' value={editingGoal.title} onChange={(e) => setEditingGoal({ ...editingGoal, title: e.target.value })} placeholder='标题' />
                          <Textarea className='text-xs' value={editingGoal.instruction} onChange={(e) => setEditingGoal({ ...editingGoal, instruction: e.target.value })} placeholder='巡检指令' />
                          <div className='flex flex-wrap items-center gap-2'>
                            <Input className='h-8 w-24 text-xs' type='number' value={editingGoal.interval_min} onChange={(e) => setEditingGoal({ ...editingGoal, interval_min: e.target.value })} />
                            <Select value={editingGoal.status} onValueChange={(v) => setEditingGoal({ ...editingGoal, status: v })}>
                              <SelectTrigger className='h-8 w-28 text-xs'><SelectValue /></SelectTrigger>
                              <SelectContent><SelectItem value='active'>进行中</SelectItem><SelectItem value='paused'>暂停</SelectItem><SelectItem value='completed'>已完成</SelectItem></SelectContent>
                            </Select>
                            <Button size='sm' className='h-8 text-xs' onClick={saveGoalEdit} disabled={busy}>保存</Button>
                            <Button size='sm' variant='outline' className='h-8 text-xs' onClick={() => setEditingGoal(null)}>取消</Button>
                          </div>
                        </div>
                      )}
                    </div>
                    <div className='flex shrink-0 flex-wrap gap-1.5'>
                      <Button variant='outline' size='sm' className='h-7 text-xs' onClick={() => setEditingGoal({ ...g })} disabled={busy}>编辑</Button>
                      {g.status === 'active' && <Button variant='outline' size='sm' className='h-7 text-xs' onClick={async () => { setBusy(true); try { await fmPost('/api/v2/fmbot/goals/update', { id: g.id, status: 'paused' }); toast.success('已暂停'); await load(false) } catch (e: any) { toast.error(e.message) } finally { setBusy(false) } }} disabled={busy}>暂停</Button>}
                      {g.status === 'paused' && <Button variant='outline' size='sm' className='h-7 text-xs' onClick={async () => { setBusy(true); try { await fmPost('/api/v2/fmbot/goals/update', { id: g.id, status: 'active' }); toast.success('已恢复'); await load(false) } catch (e: any) { toast.error(e.message) } finally { setBusy(false) } }} disabled={busy}>恢复</Button>}
                      {g.status === 'active' && <Button variant='outline' size='sm' className='h-7 text-xs' onClick={() => completeGoal(g.id)} disabled={busy}>标为完成</Button>}
                      <Button variant='outline' size='sm' className='h-7 text-xs text-destructive' onClick={() => deleteGoal(g)} disabled={busy}>删除</Button>
                    </div>
                  </div>
                )) : <Empty>暂无长期盯梢目标，在上方输入指令即可新建</Empty>}
              </div>
            </CardContent>
          </Card>

          <Card className='lg:col-span-5'>
            <CardHeader className='pb-3'>
              <CardTitle className='flex items-center gap-2 text-base'>
                <ShieldAlert className='size-4 text-amber-500' /> 高危操作审批队列（{pendingApprovals.length}）
              </CardTitle>
              <CardDescription>Agent 申请写系统工具或敏感操作时进入此队列</CardDescription>
            </CardHeader>
            <CardContent className='space-y-2.5'>
              <div className='text-xs font-semibold text-muted-foreground'>社交事件（好友/入群/被踢/解散，待审 {data?.social_pending || 0}）</div>
              {(data?.social_events || []).length ? (data?.social_events || []).slice(0, 20).map((ev: any) => (
                <div key={ev.id} className='rounded-xl border p-3'>
                  <div className='flex flex-wrap items-center justify-between gap-2'>
                    <span className='text-sm font-medium'>{SOCIAL_LABEL[ev.kind] || ev.kind}{ev.simulated ? '（模拟）' : ''}</span>
                    <Badge variant={ev.status === 'pending' ? 'destructive' : 'secondary'}>{APPROVAL_LABEL[ev.status] || (ev.status === 'info' ? '记录' : ev.status)}</Badge>
                  </div>
                  <div className='mt-1 text-xs text-muted-foreground'>
                    {ev.group_name || (ev.group_id ? `群聊 ${ev.group_id}` : '')}{ev.user_name || ev.user_id ? ` · ${ev.user_name || ev.user_id}` : ''} · {relTime(ev.created_at)}
                  </div>
                  {ev.detail && <p className='mt-1 text-xs text-muted-foreground'>{ev.detail}</p>}
                  {ev.status === 'pending' && (
                    <div className='mt-2 flex gap-1.5'>
                      <Button size='sm' className='h-7 text-xs' onClick={() => decideSocial(ev, true)} disabled={busy}>批准</Button>
                      <Button size='sm' variant='outline' className='h-7 text-xs' onClick={() => decideSocial(ev, false)} disabled={busy}>拒绝</Button>
                    </div>
                  )}
                </div>
              )) : <Empty>暂无社交事件记录</Empty>}
              <div className='pt-1 text-xs font-semibold text-muted-foreground'>高危操作审批</div>
              {approvals.length ? approvals.map((a) => (
                <div key={a.id} className='flex flex-wrap items-center justify-between gap-3 rounded-xl border p-3'>
                  <div className='min-w-0'>
                    <div className='truncate text-sm font-medium'>{a.title}</div>
<div className='font-mono text-[11px] text-muted-foreground'>{a.kind} · {a.id} · {relTime(a.created_at)}</div>
                  </div>
                  {a.status === 'pending' ? (
                    <div className='flex gap-1.5'>
                      <Button size='sm' className='h-7 text-xs' onClick={() => decideApproval(a.id, true)} disabled={busy}>
                        <CheckCircle2 className='mr-1 size-3.5' /> 批准
                      </Button>
                      <Button size='sm' variant='outline' className='h-7 text-xs' onClick={() => decideApproval(a.id, false)} disabled={busy}>
                        <XCircle className='mr-1 size-3.5' /> 拒绝
                      </Button>
                    </div>
                  ) : <Badge variant='secondary'>{APPROVAL_LABEL[a.status] || a.status}</Badge>}
                </div>
              )) : <Empty>当前无需人工审批的高危操作</Empty>}
            </CardContent>
          </Card>
        </TabsContent>

        {/* Tab 4: 对话测试台 */}
        <TabsContent value='playground' className='mt-4 grid gap-4 lg:grid-cols-12'>
          <Card className='lg:col-span-5'>
            <CardHeader className='pb-3'>
              <CardTitle className='text-base'>沙盒交互测试台</CardTitle>
              <CardDescription>直接触发线上 `fmbot` 推理循环，验证工具调用与分段排版</CardDescription>
            </CardHeader>
            <CardContent className='space-y-3'>
              <div className='flex flex-wrap gap-2'>
                <Select value={askPlat} onValueChange={(v: any) => setAskPlat(v)}>
                  <SelectTrigger className='h-8 w-28 text-xs'><SelectValue /></SelectTrigger>
                  <SelectContent>
                    <SelectItem value='qq'>QQ 渠道</SelectItem>
                    <SelectItem value='matrix'>Matrix 房间</SelectItem>
                  </SelectContent>
                </Select>
                <Select value={askHl} onValueChange={(v: any) => setAskHl(v)}>
                  <SelectTrigger className='h-8 w-32 text-xs'><SelectValue /></SelectTrigger>
                  <SelectContent>
                    <SelectItem value='auto'>拟人：按设定</SelectItem>
                    <SelectItem value='true'>拟人：强制开</SelectItem>
                    <SelectItem value='false'>拟人：强制关</SelectItem>
                  </SelectContent>
                </Select>
              </div>

              <div className='flex flex-wrap gap-1.5'>
                {[
                  { label: '自我介绍', q: 'fm 你能干嘛' },
                  { label: '实时搜索', q: '帮我查一下今天科技圈大新闻' },
                  { label: '查世界定位', q: 'fm 你现在在哪，吃的啥' },
                  { label: 'B站热榜', q: '看看今天B站热门前3是什么' },
                ].map((p) => (
                  <button
                    key={p.label}
                    type='button'
                    onClick={() => setAskText(p.q)}
                    className='rounded-full border border-border/70 bg-muted/40 px-2.5 py-1 text-[11px] text-muted-foreground hover:bg-muted hover:text-foreground'
                  >
                    {p.label}
                  </button>
                ))}
              </div>

              <div className='flex gap-2'>
                <Input
                  value={askText}
                  onChange={(e) => setAskText(e.target.value)}
                  onKeyDown={(e) => { if (e.key === 'Enter' && !isImeEnter(e) && !asking) runAsk() }}
                  placeholder='输入指令…'
                />
                <Button onClick={() => runAsk()} disabled={asking}>
                  <Play className='mr-1 size-4' /> {asking ? '推理中…' : '发送'}
                </Button>
              </div>
            </CardContent>
          </Card>

          <Card className='lg:col-span-7'>
            <CardHeader className='pb-3'>
              <div className='flex items-center justify-between'>
                <CardTitle className='text-base'>实测输出与调用步骤</CardTitle>
                {askRes && (
                  <Badge variant={askRes.ok !== false ? 'default' : 'destructive'}>
                    {askRes.ok !== false ? `${fmtMs(askRes.duration_ms || 0)} · ${askRes.model || askRes.provider || 'ok'}` : '执行失败'}
                  </Badge>
                )}
              </div>
            </CardHeader>
            <CardContent>
              {askRes ? (
                <div className='space-y-3'>
                  {askRes.error ? (
                    <div className='rounded-lg border border-destructive/40 bg-destructive/5 p-3 text-xs text-destructive'>{askRes.error}</div>
                  ) : (
                    <>
                      <pre className='whitespace-pre-wrap break-words rounded-xl border bg-muted/25 p-4 text-sm leading-relaxed'>
                        {askRes.reply || askRes.text || JSON.stringify(askRes, null, 2)}
                      </pre>
                      {Array.isArray(askRes.steps) && askRes.steps.length > 0 && (
                        <div className='space-y-1.5'>
                          <div className='text-xs font-medium text-muted-foreground'>触发工具（{askRes.steps.length}）</div>
                          <div className='flex flex-wrap gap-1.5'>
                            {askRes.steps.map((s: any, i: number) => (
                              <Badge key={i} variant='outline' className='font-mono text-[11px]'>{s.tool || s.name || 'step'}</Badge>
                            ))}
                          </div>
                        </div>
                      )}
                    </>
                  )}
                </div>
              ) : (
                <Empty>在左侧选择预设或输入测试问题，实时查看 FM 的回答与工具执行链</Empty>
              )}
            </CardContent>
          </Card>
        </TabsContent>
      </Tabs>
      <Sheet open={!!detail} onOpenChange={(o) => { if (!o) setDetail(null) }}>
        <SheetContent className='w-full overflow-y-auto sm:max-w-lg'>
          <SheetHeader>
            <SheetTitle className='font-mono text-base'>{detail?.name}</SheetTitle>
            <SheetDescription>{detail?.category || '其它能力'} · {detail?.owner_only ? '仅主人' : '全员可用'}{detail?.custom ? ` · 自造 v${detail.version || 1}` : ''}</SheetDescription>
          </SheetHeader>
          {detail && (
            <div className='space-y-4 px-4 pb-6 text-sm'>
              <div className='flex items-center justify-between rounded-xl border p-3'>
                <span>{detail.enabled === false ? '已禁用（模型不可见、调用被拒）' : '已启用'}</span>
                <Switch checked={detail.enabled !== false} disabled={toggling === detail.name}
                  onCheckedChange={async (v) => { await toggleSkill(detail, v); setDetail({ ...detail, enabled: v }) }} aria-label='启用开关' />
              </div>
              <p className='leading-relaxed text-muted-foreground'>{decodeEntities(detail.description)}</p>
              {(detail.fail_calls || 0) > 0 && (() => { const f = skillLastFailure(detail); return f ? (
                <div className='rounded-xl border border-rose-500/40 bg-rose-500/5 p-3 text-xs'>
                  <div className='font-semibold text-rose-600 dark:text-rose-400'>最近错误原因（共失败 {fmtNum(detail.fail_calls)} 次）</div>
                  <p className='mt-1 break-all font-mono text-[11px]'>{String(f.error || '失败（后端未记录错误信息）')}</p>
                  <p className='mt-1 text-muted-foreground'>{f.created_at ? `${fmtTime(f.created_at)}（${relTime(f.created_at)}）` : ''}{f.source ? ` · 来源 ${f.source}` : ''}{f.duration_ms != null ? ` · 耗时 ${fmtMs(f.duration_ms)}` : ''}</p>
                </div>) : null })()}
              <div className='grid grid-cols-3 gap-2 text-center'>
                <div className='rounded-lg border bg-muted/30 p-3'><div className='text-lg font-bold tabular-nums'>{fmtNum(detail.calls || 0)}</div><div className='text-[11px] text-muted-foreground'>总调用</div></div>
                <div className='rounded-lg border bg-muted/30 p-3'><div className='text-lg font-bold tabular-nums'>{detail.success_rate == null ? '—' : detail.success_rate + '%'}</div><div className='text-[11px] text-muted-foreground'>成功率</div></div>
                <div className='rounded-lg border bg-muted/30 p-3'><div className='text-lg font-bold tabular-nums'>{detail.avg_ms ? fmtMs(detail.avg_ms) : '—'}</div><div className='text-[11px] text-muted-foreground'>平均耗时</div></div>
              </div>
              <div className='text-xs text-muted-foreground'>最近调用：{detail.last_call_at ? `${fmtTime(detail.last_call_at)}（${relTime(detail.last_call_at)}）` : '未调用'} · 失败 {fmtNum(detail.fail_calls || 0)} 次</div>
              <div>
                <div className='mb-2 text-xs font-semibold text-muted-foreground'>最近调用记录</div>
                {(detail.recent_calls || []).length ? (detail.recent_calls || []).map((r, i) => (
                  <div key={i} className='flex items-start justify-between gap-2 border-b py-2 text-xs'>
                    <span><Badge variant={r.ok ? 'default' : 'destructive'} className='mr-1.5 h-4 px-1.5 text-[10px]'>{r.ok ? '成功' : '失败'}</Badge>
                      {r.source || 'trace'}{r.error ? ` · ${r.error}` : ''}</span>
                    <span className='shrink-0 font-mono text-muted-foreground'>{fmtTime(r.created_at)} · {fmtMs(r.duration_ms || 0)}</span>
                  </div>
                )) : <Empty>暂无调用记录</Empty>}
              </div>
              {detail.parameters && Object.keys(detail.parameters).length > 0 && (
                <div>
                  <div className='mb-2 flex items-center justify-between text-xs font-semibold text-muted-foreground'><span>参数 Schema</span>
                    <button type='button' className='underline' onClick={async () => { const ok = await copyText(JSON.stringify(detail.parameters, null, 2)); ok ? toast.success('已复制参数 Schema') : toast.error('复制失败') }}>复制</button></div>
                  <pre className='max-h-64 overflow-auto rounded-lg bg-muted/50 p-3 font-mono text-[11px]'>{JSON.stringify(detail.parameters, null, 2)}</pre>
                </div>
              )}
              <Button className='w-full' disabled={detail.enabled === false} onClick={() => { const sk = detail; setDetail(null); openTrial(sk) }}>试调用（填参数）</Button>
            </div>
          )}
        </SheetContent>
      </Sheet>
      <Sheet open={!!trial} onOpenChange={(o) => { if (!o && !trialing) setTrial(null) }}>
        <SheetContent className='w-full overflow-y-auto sm:max-w-lg'>
          <SheetHeader>
            <SheetTitle className='font-mono text-base'>试调用 {trial?.name}</SheetTitle>
            <SheetDescription>{trial ? decodeEntities(trial.description) : ''}</SheetDescription>
          </SheetHeader>
          {trial && (
            <div className='space-y-3 px-4 pb-6 text-sm'>
              {trial.enabled === false && <p className='rounded-lg border border-amber-500/40 bg-amber-500/10 p-2 text-xs'>该技能已禁用，调用会被拒绝；先启用再试。</p>}
              {(trial.owner_only || DANGEROUS_TRIAL.has(trial.name)) && <p className='rounded-lg border border-amber-500/40 bg-amber-500/10 p-2 text-xs'>该技能可能产生真实副作用，执行前会再次确认。</p>}
              {paramProps(trial).length ? paramProps(trial).map(([k, spec]) => {
                const required = (trial.parameters?.required || []).includes(k)
                return (
                  <div key={k} className='space-y-1'>
                    <label className='text-xs font-medium'>{k}{required && <span className='text-rose-500'> *</span>} <span className='font-mono text-[10px] text-muted-foreground'>{spec?.type || 'string'}</span></label>
                    {spec?.description && <p className='text-[11px] text-muted-foreground'>{String(spec.description)}</p>}
                    {Array.isArray(spec?.enum) ? (
                      <Select value={trialVals[k] || ''} onValueChange={(v) => setTrialVals({ ...trialVals, [k]: v })}>
                        <SelectTrigger className='h-8 text-xs'><SelectValue placeholder='请选择' /></SelectTrigger>
                        <SelectContent>{spec.enum.map((e: any) => <SelectItem key={String(e)} value={String(e)}>{String(e)}</SelectItem>)}</SelectContent>
                      </Select>
                    ) : spec?.type === 'boolean' ? (
                      <div className='flex items-center gap-2 text-xs'><Switch checked={trialVals[k] === 'true'} onCheckedChange={(v) => setTrialVals({ ...trialVals, [k]: String(v) })} />{trialVals[k] === 'true' ? 'true' : 'false'}</div>
                    ) : (spec?.type === 'array' || spec?.type === 'object' || k === 'code' || k === 'content' || k === 'prompt' || k === 'instruction') ? (
                      <Textarea className='font-mono text-xs' rows={3} value={trialVals[k] || ''} onChange={(e) => setTrialVals({ ...trialVals, [k]: e.target.value })} placeholder={spec?.type === 'array' ? 'JSON 数组，如 ["a"]' : spec?.type === 'object' ? 'JSON 对象，如 {}' : ''} />
                    ) : (
                      <Input className='h-8 text-xs' type={spec?.type === 'number' || spec?.type === 'integer' ? 'number' : 'text'} value={trialVals[k] || ''} onChange={(e) => setTrialVals({ ...trialVals, [k]: e.target.value })} />
                    )}
                  </div>
                )
              }) : <p className='text-xs text-muted-foreground'>该技能无参数，可直接试调用。</p>}
              <Button className='w-full' disabled={trialing || trial.enabled === false} onClick={runTrial}>
                <Play className='mr-1.5 size-3.5' />{trialing ? '调用中…' : '执行试调用'}
              </Button>
              {trialRes && (
                <div className='space-y-2'>
                  <div className='flex items-center justify-between text-xs font-semibold'><span>调用结果</span>
                    <Badge variant={trialRes.ok === false || trialRes.error ? 'destructive' : 'default'}>{trialRes.ok === false || trialRes.error ? '失败' : `成功${trialRes.duration_ms ? ' · ' + fmtMs(trialRes.duration_ms) : ''}`}</Badge></div>
                  <p className='break-all font-mono text-[11px] text-muted-foreground'>参数：{JSON.stringify(trialRes._args || {})}</p>
                  {trialRes.error
                    ? <div className='rounded-lg border border-destructive/40 bg-destructive/5 p-3 text-xs text-destructive break-all'>{String(trialRes.error)}</div>
                    : <pre className='max-h-80 overflow-auto whitespace-pre-wrap break-words rounded-xl border bg-muted/25 p-3 text-xs leading-relaxed'>{trialRes.reply || trialRes.text || JSON.stringify(trialRes, null, 2)}</pre>}
                  {Array.isArray(trialRes.steps) && trialRes.steps.length > 0 && (
                    <div className='flex flex-wrap gap-1.5'>{trialRes.steps.map((st: any, i: number) => <Badge key={i} variant='outline' className='font-mono text-[11px]'>{st.tool || st.name || 'step'}{st.ok === false ? ' ✗' : ''}</Badge>)}</div>
                  )}
                  <button type='button' className='text-[11px] underline text-muted-foreground' onClick={async () => { (await copyText(JSON.stringify(trialRes, null, 2))) ? toast.success('已复制原始结果') : toast.error('复制失败') }}>复制原始 JSON</button>
                </div>
              )}
            </div>
          )}
        </SheetContent>
      </Sheet>
    </div>
  )
}
