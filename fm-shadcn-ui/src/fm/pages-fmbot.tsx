import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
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
import { confirmAsk, Empty, ErrorState, PageHeader, PageSkeleton, QQAvatar, RefreshStamp, useAutoRefresh } from './app'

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
  daily7?: number[]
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

const SKILL_CN: Record<string,string> = {
  tool_enable:'工具启用', chat_model_manage:'模型管理', admin_status:'后台状态', account_balance:'账户余额',
  run_python:'运行 Python', run_shell:'运行 Shell', web_browse:'网页浏览', web_search:'联网搜索',
  forge_skill:'打造技能', self_improve:'自我改进', improve_skill:'改进技能', list_custom_skills:'自造技能列表',
  humanlike_mode:'拟人模式', trigger_manage:'触发词管理', group_control:'群组控制', workspace_write:'写工作区',
  workspace_read:'读工作区', goal_add:'新增盯梢', goal_list:'盯梢列表', goal_complete:'完成盯梢',
  chat_log:'聊天记录', chat_search:'聊天搜索', memory_search:'记忆搜索', sender_memory:'发送者记忆',
  memory_save:'保存记忆', qq_like_max:'QQ 点赞', qzone_publish:'发 QQ 空间', qzone_read:'读 QQ 空间',
  qzone_interact:'QQ 空间互动', world_where:'世界足迹位置', world_go:'世界足迹移动', bili_hot:'B站热门',
  bili_search:'B站搜索', fanqie_reading:'番茄阅读',
  typing_domain:'打字发文', ai_draw:'AI 生图', audio_generate:'音频生成', typst_render:'Typst 渲染',
  meme_pick:'表情包选取', send_file:'发送文件', qq_group_members:'群成员列表', qq_member_info:'成员信息',
  relay_message:'消息转发', project_manage:'项目管理', code_exec:'代码执行', code_git:'Git 操作',
  chat_memory:'聊天记忆', chat_persona:'聊天人设', member_style:'成员风格',
}
function skillCn(name: string): string { return SKILL_CN[name] || name }
function SkillName({ name, className }: { name: string; className?: string }) {
  const cnName = SKILL_CN[name]
  if (!cnName) return <span className={className}><span className='font-mono'>{name}</span></span>
  return <span className={className}><span className='font-medium'>{cnName}</span> <span className='font-mono text-[10px] text-muted-foreground'>{name}</span></span>
}
function Spark7({ data }: { data?: number[] }) {
  const vals = (data && data.length === 7) ? data : [0,0,0,0,0,0,0]
  const max = Math.max(1, ...vals)
  const pts = vals.map((v,i)=>`${(i*10).toFixed(1)},${(18-(v/max)*16).toFixed(1)}`).join(' ')
  return (
    <svg width='60' height='20' viewBox='0 0 60 20' className='shrink-0' aria-label={`近7天调用 ${vals.join('/')}`}>
      <title>{`近7天：${vals.join(' / ')}`}</title>
      <polyline points={pts} fill='none' stroke='currentColor' strokeWidth='1.5' className='text-primary/80' />
      {vals.map((v,i)=>(<circle key={i} cx={i*10} cy={18-(v/max)*16} r='1.6' className='fill-primary/80' />))}
    </svg>
  )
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
    active_model?: string
    agy_model?: string
    codex_model?: string
    deepseek_model?: string
    onebot_enabled?: boolean
    matrix_enabled?: boolean
    matrix_active_rooms?: string[]
  }
  config?: {
    primary_provider?: string
    active_model?: string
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
  traces?: { id: string; source: string; prompt: string; steps_json?: string; steps?: any; duration_ms?: number; created_at?: number; final_answer?: string; provider?: string; conv_key?: string; sender_id?: string; sender_name?: string; message_id?: string }[]
  traces_total?: number
  trace_stats?: { day?: string; tz?: string; count?: number; fail?: number; p50_ms?: number; p90_ms?: number }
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
function durClass(ms: number): string {
  if (ms >= 180000) return 'font-bold text-red-500'
  if (ms >= 60000) return 'font-semibold text-orange-500'
  if (ms >= 15000) return 'font-semibold text-amber-500'
  return 'text-muted-foreground'
}
function shortModel(raw?: string): string {
  if (!raw) return ''
  const parts = String(raw).split('→').map(x=>x.trim()).filter(Boolean)
  const label = parts.map(part=>{
    const relay = part.includes('·接力')
    const m = (part.replace(/·接力/g,'').split(':').pop() || '')
    const name = m.replace(/-(medium|low|high)$/,'').replace(/^gemini-/,'Gemini ').replace(/^gpt-/,'GPT-').replace(/^deepseek-/,'DeepSeek ').replace(/-/g,' ')
    return relay ? `${name}·接力` : name
  }).join(' → ')
  return label
}
function providerLabel(t: any): string {
  const raw = String(t?.provider || '')
  const actual = traceSteps(t).some((st:any)=>Array.isArray(st.provider_chain)) || raw.includes('·接力') || raw.includes('→')
  return actual ? shortModel(raw) : `${shortModel(raw)}（旧·通道名）`
}
function traceDayLabel(ts?: number): string {
  if (!ts) return '未知日期'
  const d = new Date(ts < 1e12 ? ts * 1000 : ts)
  const today = new Date(); const yday = new Date(Date.now() - 86400000)
  const same = (a: Date, b: Date) => a.getFullYear() === b.getFullYear() && a.getMonth() === b.getMonth() && a.getDate() === b.getDate()
  const wd = ['周日','周一','周二','周三','周四','周五','周六'][d.getDay()]
  const base = `${d.getMonth() + 1}月${d.getDate()}日 ${wd}`
  return same(d, today) ? `今天 · ${base}` : same(d, yday) ? `昨天 · ${base}` : base
}
function traceChatTarget(t: any): { id: string; kind: string } | null {
  const ck = String(t?.conv_key || '')
  let m = ck.match(/qq_group_(\d+)/); if (m) return { id: m[1], kind: 'group' }
  m = ck.match(/qq_priv_(\d+)/); if (m) return { id: m[1], kind: 'private' }
  m = ck.match(/(group|private)[_-]?(\d+)/); if (m) return { id: m[2], kind: m[1] }
  return null
}
function senderLabel(t: any): string {
  const name = String(t?.sender_name || '').trim()
  const id = String(t?.sender_id || '').trim()
  if (name) return name
  if (id === 'owner') return '主人'
  return /^\d{5,13}$/.test(id) ? `QQ ${id}` : ''
}
function inlineMd(text: string) {
  return text.split(/(\*\*[^*]+\*\*|`[^`]+`)/g).map((part,i)=>{
    if (part.startsWith('**')&&part.endsWith('**')) return <strong key={i} className='font-semibold'>{part.slice(2,-2)}</strong>
    if (part.startsWith('`')&&part.endsWith('`')) return <code key={i} className='rounded bg-muted px-1 font-mono text-[11px]'>{part.slice(1,-1)}</code>
    return <span key={i}>{part}</span>
  })
}
function TraceMarkdown({ text }: { text: string }) {
  const nodes: any[] = []; let inCode=false; const buf: string[]=[]
  text.split(/\r?\n/).forEach((line,idx)=>{
    const t=line.trim()
    if (t.startsWith('```')) { if(inCode){nodes.push(<pre key={idx} className='my-1.5 overflow-x-auto rounded bg-muted p-2 font-mono text-[11px]'>{buf.join('\n')}</pre>);buf.length=0;inCode=false}else inCode=true; return }
    if (inCode){buf.push(line);return}
    if(!t){nodes.push(<div key={idx} className='h-1.5'/>);return}
    if(/^#{1,3}\s/.test(t)){nodes.push(<div key={idx} className='mt-2 text-xs font-semibold'>{inlineMd(t.replace(/^#{1,3}\s/,''))}</div>);return}
    if(/^[-*]\s+/.test(t)){nodes.push(<div key={idx} className='flex gap-1.5 pl-1'><span className='text-muted-foreground'>•</span><span>{inlineMd(t.replace(/^[-*]\s+/,''))}</span></div>);return}
    const m=t.match(/^(\d+\.)\s+(.*)$/)
    if(m){nodes.push(<div key={idx} className='flex gap-1.5 pl-1'><span className='font-mono text-[11px] text-muted-foreground'>{m[1]}</span><span>{inlineMd(m[2])}</span></div>);return}
    nodes.push(<p key={idx}>{inlineMd(line)}</p>)
  })
  if(inCode&&buf.length) nodes.push(<pre key='e' className='my-1.5 overflow-x-auto rounded bg-muted p-2 font-mono text-[11px]'>{buf.join('\n')}</pre>)
  return <div className='space-y-0.5 text-xs leading-relaxed'>{nodes}</div>
}
function DurationBar({ trace }: { trace: any }) {
  const total = Math.max(1, trace.duration_ms || 0)
  const steps = traceSteps(trace).filter((st:any)=>(st.duration_ms||0)>0)
  const toolMs = steps.reduce((a:number,st:any)=>a+(st.duration_ms||0),0)
  const waitMs = Math.max(0, total-toolMs)
  const colors=['bg-sky-500','bg-violet-500','bg-emerald-500','bg-amber-500','bg-pink-500','bg-cyan-500']
  return (
    <div>
      <div className='flex h-2.5 w-full overflow-hidden rounded-full bg-muted' title={`总 ${fmtMs(total)}`}>
        {waitMs>0 && <div className='bg-muted-foreground/40' style={{width:`${Math.max(1,waitMs/total*100)}%`}} title={`模型等待 ${fmtMs(waitMs)}`} />}
        {steps.map((st:any,i:number)=>(<div key={i} className={colors[i%colors.length]} style={{width:`${Math.max(1,(st.duration_ms||0)/total*100)}%`}} title={`${st.tool||st.name} ${fmtMs(st.duration_ms||0)}`} />))}
      </div>
      <div className='mt-1.5 flex flex-wrap gap-x-3 gap-y-0.5 text-[11px] text-muted-foreground'>
        <span>模型等待 {fmtMs(waitMs)}</span>
        {steps.map((st:any,i:number)=>(<span key={i}><span className={`mr-1 inline-block size-2 rounded-sm ${colors[i%colors.length]}`} />{st.tool||st.name} {fmtMs(st.duration_ms||0)}</span>))}
        {!steps.length && <span>未调工具，全部为模型生成</span>}
      </div>
    </div>
  )
}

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
  const [forgeOpen, setForgeOpen] = useState<boolean | null>(null)
  const [refsOpen, setRefsOpen] = useState<boolean | null>(null)
  const [dismissedProposals, setDismissedProposals] = useState<string[]>(() => { try { return JSON.parse(localStorage.getItem('fm-forge-dismissed') || '[]') } catch { return [] } })

  // 原生工具检索过滤
  const [skillQuery, setSkillQuery] = useState('')
  const [skillCat, setSkillCat] = useState('全部')
  const [onlyOwner, setOnlyOwner] = useState<'all' | 'public' | 'owner'>('all')

  // 推理轨迹选中项
  const [selectedTraceId, setSelectedTraceId] = useState<string>('')
  const [showAllSkills, setShowAllSkills] = useState(false)
  const [traceFilter, setTraceFilterState] = useState<'issues'|'all'|'fail'|'slow'|'direct'>(() => { try { const v=localStorage.getItem('fm-trace-filter'); return (['issues','all','fail','slow','direct'].includes(v||'') ? v : 'issues') as any } catch { return 'issues' } })
  const setTraceFilter = (v: 'issues'|'all'|'fail'|'slow'|'direct') => { setTraceFilterState(v); try { localStorage.setItem('fm-trace-filter', v) } catch {} }
  const [convNames, setConvNames] = useState<Record<string,string>>({})
  const [answerOpen, setAnswerOpen] = useState(false)
  useEffect(() => { setAnswerOpen(false) }, [selectedTraceId])
  useEffect(() => {
    fmGet('/api/v2/chats').then((r:any)=>{
      const map: Record<string,string>={}
      ;(r.items||[]).forEach((c:any)=>{ if(c.chat_id!=null&&c.name) map[`${c.kind}:${c.chat_id}`]=c.name })
      setConvNames(map)
    }).catch(()=>{})
  }, [])
  const convLabel = (ck?: string): string => {
    if (!ck) return ''
    const m=String(ck).match(/(group|private)[_-]?(\d+)/)
    if (m) return convNames[`${m[1]}:${m[2]}`] || (m[1]==='group' ? `群 ${m[2]}` : `好友 ${m[2]}`)
    if (String(ck).includes('admin_studio')) return '后台测试台'
    return String(ck)
  }
  const [traceQuery, setTraceQuery] = useState('')
  const [neverSel, setNeverSel] = useState<Set<string>>(new Set())
  const [batchBusy, setBatchBusy] = useState(false)
  const [extraTraces, setExtraTraces] = useState<any[]>([])
  const [tracesTotal, setTracesTotal] = useState(0)
  const [traceStats, setTraceStats] = useState<any>(null)
  const [loadingMoreTraces, setLoadingMoreTraces] = useState(false)
  const [newTraceCount, setNewTraceCount] = useState(0)
  const tabRef = useRef(tab); tabRef.current = tab
  const knownTraceIdsRef = useRef<Set<string>>(new Set())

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
  const [askModel, setAskModel] = useState('default')
  const [askModelB, setAskModelB] = useState('deepseek:deepseek-flash:low')
  const [apifuliOpts, setApifuliOpts] = useState<{ v: string; label: string }[]>([])
  useEffect(() => {
    fmGet('/api/v2/models/apifuli?models=1', 30000).then((r: any) => {
      const models: string[] = r?.models?.length ? r.models : (r?.model ? [r.model] : [])
      setApifuliOpts(models.slice(0, 40).map((m) => ({ v: `apifuli:${m}:low`, label: `apifuli · ${m}` })))
    }).catch(() => {})
  }, [])
  const [askCompare, setAskCompare] = useState(false)
  const [askCtx, setAskCtx] = useState('sandbox')
  const [askSession, setAskSession] = useState(() => Math.random().toString(36).slice(2, 8))
  const [askMsgs, setAskMsgs] = useState<any[]>([])
  const [askCases, setAskCases] = useState<string[]>(() => { try { return JSON.parse(localStorage.getItem('fm-test-cases') || '[]') } catch { return [] } })
  const saveCases = (cs: string[]) => { setAskCases(cs); try { localStorage.setItem('fm-test-cases', JSON.stringify(cs)) } catch {} }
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

  const load = useCallback(async (manual = false, forceTraces = false) => {
    try {
      const res = await fmGet<OverviewData>('/api/v2/fmbot/overview', 15000)
      if (res?.traces_total) setTracesTotal(res.traces_total)
      if (res?.trace_stats) setTraceStats(res.trace_stats)
      setData((prev: any) => {
        // 轨迹页打开时自动刷新不替换列表（不打乱选中/滚动），只提示新记录数；手动刷新或点提示才换新
        if (!forceTraces && !manual && tabRef.current === 'traces' && prev?.traces?.length && res?.traces?.length) {
          const known = new Set((prev.traces || []).map((t: any) => t.id))
          const fresh = (res.traces || []).filter((t: any) => !known.has(t.id)).length
          if (fresh > 0) setNewTraceCount(fresh)
          return { ...res, traces: prev.traces }
        }
        return res || {}
      })
      setLoadErr(''); setRefreshAt(Date.now())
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

  const MODEL_OPTS = [
    { v: 'default', label: '默认（当前设置）' },
    { v: 'agy:gemini-4-neon-medium:medium', label: 'Gemini 4 Neon · medium' },
    { v: 'agy:gemini-4-hydrogen-medium:medium', label: 'Gemini 4 Hydrogen · medium' },
    { v: 'agy:gemini-4-hydrogen-low:low', label: 'Gemini 4 Hydrogen · low' },
    { v: 'codex:fm-codex:low', label: 'GPT（Codex）· low' },
    { v: 'deepseek:deepseek-flash:low', label: 'DeepSeek Flash · low' },
    { v: 'deepseek:deepseek-chat:low', label: 'DeepSeek Chat · low' },
    ...apifuliOpts,
  ]
  const modelLabel = (v: string) => MODEL_OPTS.find((m) => m.v === v)?.label || v
  const runAskOne = async (txt: string, modelVal: string, suffix: string) => {
    const payload: Record<string, unknown> = {
      text: txt,
      conv_key: `admin_studio_test_${askSession}${suffix}`,
      platform: askPlat,
      is_owner: true,
    }
    if (askCtx !== 'sandbox') {
      const [kind, id] = askCtx.split(':')
      payload.chat_kind = kind; payload.chat_id = id
    }
    if (askHl === 'true') payload.humanlike = true
    if (askHl === 'false') payload.humanlike = false
    if (modelVal !== 'default') {
      const _parts = modelVal.split(':')
      const provider = _parts[0]; const effort = _parts[_parts.length - 1]; const model = _parts.slice(1, -1).join(':')
      payload.model = { provider, model, effort }
    }
    return fmPost('/api/v2/fmbot/ask', payload, 120000)
  }
  const runAsk = async (overrideText?: string) => {
    const txt = (overrideText ?? askText).trim()
    if (!txt || asking) return toast.warning('请输入测试指令或问题')
    setAskText('')
    setAskMsgs((m) => [...m, { role: 'user', text: txt }])
    setAsking(true)
    try {
      if (askCompare) {
        const [ra, rb] = await Promise.allSettled([runAskOne(txt, askModel, '_a'), runAskOne(txt, askModelB, '_b')])
        const mk = (r: any, mv: string) => r.status === 'fulfilled'
          ? { role: 'fm', res: r.value, modelVal: mv }
          : { role: 'fm', res: { ok: false, error: r.reason?.message || '调用失败' }, modelVal: mv }
        setAskMsgs((m) => [...m, mk(ra, askModel), mk(rb, askModelB)])
        if (ra.status === 'fulfilled') setAskRes(ra.value)
      } else {
        const r = await runAskOne(txt, askModel, '')
        setAskRes(r)
        setAskMsgs((m) => [...m, { role: 'fm', res: r, modelVal: askModel }])
      }
      await load(false)
    } catch (e: any) {
      setAskMsgs((m) => [...m, { role: 'fm', res: { ok: false, error: e?.message || '调用失败' }, modelVal: askModel }])
    } finally { setAsking(false) }
  }
  const clearAsk = () => { setAskSession(Math.random().toString(36).slice(2, 8)); setAskMsgs([]); setAskRes(null); toast.success('已清空，开始新会话') }

  const h = data?.health || {}
  const c = data?.config || {}
  const builtins = data?.builtin_skills || []
  const skills = data?.skills || []
  const goals = data?.goals || []
  const approvals = data?.approvals || []
  const traces = useMemo(() => {
    const seen = new Set<string>(); const out: any[] = []
    for (const t of [...(data?.traces || []), ...extraTraces]) {
      if (!t?.id || seen.has(t.id)) continue
      seen.add(t.id); out.push(t)
    }
    return out.sort((a, b) => (b.created_at || 0) - (a.created_at || 0))
  }, [data?.traces, extraTraces])
  useEffect(() => { knownTraceIdsRef.current = new Set(traces.map((t: any) => t.id)) }, [traces])
  const refs = data?.reflections || []
  const repeatProposals = (() => {
    const counts = new Map<string, { tools: string[]; n: number; sample: string }>()
    for (const t of (data?.traces || [])) {
      const steps = (t as any).steps || (t as any).tool_calls || []
      const tools = steps.map((x: any) => x.tool || x.name).filter(Boolean)
      if (tools.length < 2) continue
      const key = tools.join('>')
      const cur = counts.get(key) || { tools, n: 0, sample: String((t as any).prompt || '') }
      cur.n += 1; counts.set(key, cur)
    }
    return [...counts.entries()].filter(([k, v]) => v.n >= 3 && !dismissedProposals.includes(k))
      .sort((a, b) => b[1].n - a[1].n).slice(0, 3)
  })()
  const dismissProposal = (key: string) => {
    const next = [...dismissedProposals, key]; setDismissedProposals(next)
    try { localStorage.setItem('fm-forge-dismissed', JSON.stringify(next)) } catch {}
  }
  const pendingApprovals = approvals.filter((a) => a.status === 'pending')
  const activeGoals = goals.filter((g) => g.status === 'active')

  const allSkills: BuiltinSkill[] = useMemo(() => [
    ...builtins,
    ...skills.map((s: any) => ({ name: s.name, description: s.description || '', category: '自造工具', owner_only: false,
      enabled: s.enabled !== false, calls: s.calls || 0, ok_calls: s.ok_calls || 0, fail_calls: s.fail_calls || 0,
      success_rate: s.success_rate, last_call_at: s.last_call_at, recent_calls: s.recent_calls || [], daily7: s.daily7 || [0,0,0,0,0,0,0], custom: true, version: s.version, author: s.author })),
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
      return b.name.toLowerCase().includes(q) || skillCn(b.name).includes(q) || b.description.toLowerCase().includes(q) || (b.category || '').toLowerCase().includes(q)
    })
    const rank = (b: BuiltinSkill) => (b.enabled === false ? 2 : (skillAbnormal(b) ? 0 : 1))
    return [...list].sort((a, b) =>
      sortBy === 'name' ? a.name.localeCompare(b.name)
      : sortBy === 'calls' ? (b.calls || 0) - (a.calls || 0)
      : sortBy === 'recent' ? (b.last_call_at || 0) - (a.last_call_at || 0)
      : rank(a) - rank(b) || (b.last_call_at || 0) - (a.last_call_at || 0))
  }, [allSkills, skillQuery, skillCat, onlyOwner, statusFilter, sortBy])

  const jumpToToolTraces = (name: string) => { setTraceFilter('fail'); setTraceQuery(name); setSelectedTraceId(''); setTab('traces') }
  const batchDisableNever = async () => {
    const names = [...neverSel].filter((n) => allSkills.some((x) => x.name === n && !(x.calls || 0) && x.enabled !== false))
    if (!names.length || batchBusy) return
    if (!(await confirmAsk(`批量禁用 ${names.length} 个从没用过的技能？`, names.map((n)=>`${skillCn(n)}（${n}）`).join('、') + '。禁用后模型看不到这些工具，可随时在全部技能里重新启用。', true))) return
    setBatchBusy(true)
    let ok = 0; const failed: string[] = []
    for (const n of names) {
      try { await fmPost('/api/v2/fmbot/skills/toggle', { name: n, enabled: false }, 12000); ok++ } catch { failed.push(n) }
    }
    setBatchBusy(false); setNeverSel(new Set())
    if (failed.length) toast.error(`已禁用 ${ok} 个，失败 ${failed.length} 个：${failed.join('、')}`)
    else toast.success(`已批量禁用 ${ok} 个技能（重启不丢）`)
    await load(false)
  }
  const troubleSkills = useMemo(() => allSkills.filter((sk) => {
    if (sk.enabled === false || !(sk.calls || 0)) return false
    const lf = skillLastFailure(sk)
    const recentFail = !!lf?.created_at && Date.now() / 1000 - lf.created_at < 7 * 86400
    return skillAbnormal(sk) || (recentFail && sk.success_rate != null && sk.success_rate < 80) || (sk.avg_ms || 0) > 15000
  }).sort((a, b) => (skillLastFailure(b)?.created_at || b.last_call_at || 0) - (skillLastFailure(a)?.created_at || a.last_call_at || 0)), [allSkills])
  const topSkills = useMemo(() => [...allSkills].filter((x) => (x.calls || 0) > 0).sort((a, b) => (b.calls || 0) - (a.calls || 0)).slice(0, 8), [allSkills])
  const neverSkills = useMemo(() => allSkills.filter((x) => !(x.calls || 0)), [allSkills])
  const traceHasFail = (t: any) => traceSteps(t).some((st: any) => st.ok === false || st.error)
  const filteredTraces = useMemo(() => {
    const q = traceQuery.trim().toLowerCase()
    return traces.filter((t: any) => {
      if (traceFilter === 'issues' && !(traceHasFail(t) || (t.duration_ms || 0) >= 15000)) return false
      if (traceFilter === 'fail' && !traceHasFail(t)) return false
      if (traceFilter === 'slow' && (t.duration_ms || 0) < 15000) return false
      if (traceFilter === 'direct' && traceSteps(t).some((st: any) => st.tool || st.name)) return false
      if (q && !(`${t.prompt || ''} ${t.final_answer || ''} ${t.provider || ''} ${t.conv_key || ''} ${convLabel(t.conv_key)} ${t.sender_name || ''} ${t.sender_id || ''} ${traceSteps(t).map((st:any)=>st.tool||st.name||'').join(' ')}`.toLowerCase().includes(q))) return false
      return true
    })
  }, [traces, traceFilter, traceQuery, convNames])
  const activeTrace = useMemo(() => {
    if (!filteredTraces.length) return null
    return filteredTraces.find((t) => t.id === selectedTraceId) || filteredTraces[0]
  }, [filteredTraces, selectedTraceId])
  const traceCounts = useMemo(() => ({
    all: traces.length,
    issues: traces.filter((t:any)=>traceHasFail(t)||(t.duration_ms||0)>=15000).length,
    fail: traces.filter((t:any)=>traceHasFail(t)).length,
    slow: traces.filter((t:any)=>(t.duration_ms||0)>=15000).length,
    direct: traces.filter((t:any)=>!traceSteps(t).some((st:any)=>st.tool||st.name)).length,
  }), [traces])
  // 轨迹页轮询新记录：只提示 +N，不自动插入列表打乱选中
  useEffect(() => {
    if (tab !== 'traces') return
    const tick = async () => {
      if (document.visibilityState !== 'visible') return
      try {
        const r: any = await fmGet('/api/v2/fmbot/traces?limit=20&offset=0', 8000)
        if (r?.total) setTracesTotal(r.total)
        if (r?.stats) setTraceStats(r.stats)
        const fresh = (r?.traces || []).filter((t: any) => t?.id && !knownTraceIdsRef.current.has(t.id)).length
        if (fresh > 0) setNewTraceCount(fresh)
      } catch {}
    }
    const t = window.setInterval(tick, 20000)
    return () => window.clearInterval(t)
  }, [tab])
  const refreshTraces = async () => {
    setExtraTraces([]); setNewTraceCount(0)
    await load(true, true)
  }
  const loadMoreTraces = async () => {
    if (loadingMoreTraces) return
    setLoadingMoreTraces(true)
    try {
      const r: any = await fmGet(`/api/v2/fmbot/traces?limit=100&offset=${traces.length}`, 12000)
      if (r?.total) setTracesTotal(r.total)
      if (r?.stats) setTraceStats(r.stats)
      const rows = (r?.traces || []).filter((t: any) => t?.id && !knownTraceIdsRef.current.has(t.id))
      if (rows.length) setExtraTraces((prev) => [...prev, ...rows])
      else toast.info('没有更早的轨迹了')
    } catch (e: any) { toast.error(e?.message || '加载更多轨迹失败') }
    finally { setLoadingMoreTraces(false) }
  }
  const todayStats = useMemo(() => {
    if (traceStats && typeof traceStats.count === 'number') return traceStats
    const start = new Date(); start.setHours(0, 0, 0, 0)
    const rows = traces.filter((t: any) => (t.created_at || 0) * 1000 >= start.getTime())
    const ds = rows.map((t: any) => t.duration_ms || 0).sort((a: number, b: number) => a - b)
    const pct = (p: number) => ds.length ? ds[Math.min(ds.length - 1, Math.floor((ds.length - 1) * p))] : 0
    return { count: rows.length, fail: rows.filter((t: any) => traceHasFail(t)).length, p50_ms: pct(0.5), p90_ms: pct(0.9), _local: true }
  }, [traceStats, traces])
  useEffect(() => {
    if (tab !== 'traces') return
    const onKey = (e: KeyboardEvent) => {
      const el = e.target as HTMLElement
      if (el && (el.tagName==='INPUT'||el.tagName==='TEXTAREA'||el.isContentEditable)) return
      if (e.key !== 'ArrowDown' && e.key !== 'ArrowUp') return
      e.preventDefault()
      const idx = filteredTraces.findIndex((t:any)=>t.id===activeTrace?.id)
      const next = e.key==='ArrowDown' ? Math.min(filteredTraces.length-1, idx+1) : Math.max(0, idx-1)
      if (filteredTraces[next]) setSelectedTraceId(filteredTraces[next].id)
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [tab, filteredTraces, activeTrace])

  if (loading && !data) return <PageSkeleton variant='overview' />
  if (!data && loadErr) return <ErrorState message={loadErr} onRetry={() => load(true)} />

  const provider = h.primary_provider || c.primary_provider || 'agy'
  const activeModelName =
    h.active_model || c.active_model ||
    (provider === 'codex'
      ? h.codex_model || c.codex_model || 'gpt-6.2-sol'
      : h.agy_model || c.agy_model || 'gemini-4-neon-medium')
  const intervalMin = Math.max(1, Math.round((c.autonomy_interval_sec || 900) / 60))
  const isPlay = tab === 'playground'

  return (
    <div className={isPlay ? 'fm-skills-play space-y-2' : 'space-y-5'}>
      <PageHeader
        compact={isPlay}
        title='技能与盯梢'
        desc='Agent 全量能力目录、自主推理调用轨迹、定时盯梢目标与沙盒对话测试'
        actions={
          <>
            {!isPlay && (
              <Button variant='outline' size='sm' onClick={() => setTab('playground')}>
                <Play className='mr-1.5 size-3.5' /> 去测试台
              </Button>
            )}
            {!isPlay && <RefreshStamp at={refreshAt} />}
            <Button variant='outline' size='sm' className={isPlay ? 'hidden sm:inline-flex' : undefined} onClick={runHeartbeat} disabled={busy}>
              <Zap className='mr-1.5 size-3.5' /> {busy ? '巡检中…' : '立即巡检'}
            </Button>
          </>
        }
      />

      {/* 紧凑单行状态条（取代原有 4 张大片留白卡片） */}
      <Card data-fm-play-status>
        <CardContent className={isPlay
          ? 'flex flex-nowrap items-center justify-between gap-2 px-3 py-1.5 sm:px-4'
          : 'flex flex-wrap items-center justify-between gap-4 py-3.5'}>
          <div className={isPlay ? 'flex min-w-0 flex-nowrap items-center gap-x-3 text-xs' : 'flex min-w-0 max-w-full flex-wrap items-center gap-x-5 gap-y-2 text-xs'}>
            <div className='flex min-w-0 items-center gap-2'>
              <span className={cn('size-2 shrink-0 rounded-full', h.ok ? 'bg-emerald-500 animate-pulse' : 'bg-rose-500')} />
              <span className='font-semibold whitespace-nowrap text-foreground'>{h.ok ? 'FMBot 在线' : '离线'}</span>
              <Badge variant='secondary' className='min-w-0 max-w-[40vw] shrink truncate font-mono text-[11px] sm:max-w-none'>{provider} · {activeModelName}</Badge>
            </div>
            <div className={isPlay ? 'hidden' : 'flex items-center gap-1.5 text-muted-foreground'}>
              <Bot className='size-3.5 text-primary/80' />
              <span>通道</span>
              <span className='font-semibold text-foreground tabular-nums'>
                {(c.active_users || []).length} 私 · {(c.active_groups || []).length} 群 · {(c.matrix_active_rooms || []).length} MX
              </span>
            </div>
            <div className={isPlay ? 'hidden items-center gap-1.5 text-muted-foreground sm:flex' : 'flex items-center gap-1.5 text-muted-foreground'}>
              <Wrench className='size-3.5 text-primary/80' />
              <span>技能</span>
              <span className='font-semibold text-foreground tabular-nums'>{builtins.length} 原生 · {skills.length} 自造 · 禁用 {allSkills.filter((x) => x.enabled === false).length}</span>
            </div>
            <div className={isPlay ? 'hidden' : 'flex items-center gap-1.5 text-muted-foreground'}>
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
        <TabsList className={isPlay ? 'flex h-auto w-full flex-nowrap justify-start gap-1 overflow-x-auto p-0.5' : 'h-auto flex-wrap gap-1 p-1'}>
          <TabsTrigger value='catalog' className={isPlay ? 'shrink-0 gap-1.5 px-2.5 py-1 text-xs' : 'gap-1.5 px-3 py-1.5'}>
            <Sparkles className='size-3.5' /> 能力全景{builtins.length + skills.length ? ` (${builtins.length + skills.length})` : ''}
          </TabsTrigger>
          <TabsTrigger value='traces' className={isPlay ? 'shrink-0 gap-1.5 px-2.5 py-1 text-xs' : 'gap-1.5 px-3 py-1.5'}>
            <Terminal className='size-3.5' /> 推理轨迹{traces.length ? ` (${traces.length})` : ''}
          </TabsTrigger>
          <TabsTrigger value='goals' className={isPlay ? 'shrink-0 gap-1.5 px-2.5 py-1 text-xs' : 'gap-1.5 px-3 py-1.5'}>
            <Activity className='size-3.5' /> 盯梢与审批{activeGoals.length + pendingApprovals.length ? ` (${activeGoals.length + pendingApprovals.length})` : ''}
          </TabsTrigger>
          <TabsTrigger value='playground' className={isPlay ? 'shrink-0 gap-1.5 px-2.5 py-1 text-xs' : 'gap-1.5 px-3 py-1.5'}>
            <Cpu className='size-3.5' /> 对话测试台
          </TabsTrigger>
        </TabsList>

        {/* Tab 1: 能力全景（原生 38 工具目录 + 自造工具 + 进化经验） */}
        <TabsContent value='catalog' className='mt-4 space-y-5'>
          <div className='grid gap-4 lg:grid-cols-3'>
            <Card className={troubleSkills.length ? 'border-rose-500/40' : undefined}>
              <CardHeader className='pb-2'><CardTitle className='text-base'>最近出事（{troubleSkills.length}）</CardTitle><CardDescription>近7天失败且成功率&lt;80%，或平均耗时&gt;15秒；点击看失败轨迹</CardDescription></CardHeader>
              <CardContent className='space-y-1.5'>
                {troubleSkills.length ? troubleSkills.slice(0, 8).map((sk) => (
                  <button key={sk.name} type='button' onClick={() => jumpToToolTraces(sk.name)} title='查看该工具失败的推理轨迹' className='flex w-full items-center justify-between gap-2 rounded-lg border border-border/60 px-2.5 py-2 text-left text-xs hover:bg-muted/40'>
                    <span className='min-w-0'><SkillName name={sk.name} className='font-semibold' /><span className='block truncate text-[11px] text-rose-500' title={skillLastError(sk)}>{skillLastError(sk) || '失败（旧记录未保存原因）'}</span></span>
                    <span className='shrink-0 text-right tabular-nums text-muted-foreground'>成功率 {sk.success_rate ?? '—'}%<span className='block'>{relTime(skillLastFailure(sk)?.created_at || sk.last_call_at)}</span></span>
                  </button>)) : <p className='text-xs text-muted-foreground'>近7天没有需要关注的技能，FM 状态正常。</p>}
              </CardContent>
            </Card>
            <Card>
              <CardHeader className='pb-2'><CardTitle className='text-base'>最常用</CardTitle><CardDescription>按累计调用次数 · 近7天趋势</CardDescription></CardHeader>
              <CardContent className='space-y-1.5'>
                {topSkills.map((sk) => (
                  <button key={sk.name} type='button' onClick={() => setDetail(sk)} className='flex w-full items-center justify-between gap-2 rounded-lg px-2.5 py-1.5 text-left text-xs hover:bg-muted/40'>
                    <span className='min-w-0'><SkillName name={sk.name} className='block truncate' /><span className='block text-[11px] text-muted-foreground'>最近 {relTime(sk.last_call_at)}</span></span>
                    <Spark7 data={sk.daily7} />
                    <span className='shrink-0 text-right tabular-nums text-muted-foreground'>{fmtNum(sk.calls)} 次<span className='block'>{sk.success_rate ?? '—'}%</span></span>
                  </button>))}
              </CardContent>
            </Card>
            <Card>
              <CardHeader className='pb-2'><CardTitle className='text-base'>从没用过（{neverSkills.length}）</CardTitle><CardDescription>勾选后可批量禁用，点名称看详情</CardDescription></CardHeader>
              <CardContent>
                {neverSkills.length ? (<>
                  <div className='mb-2 flex flex-wrap items-center gap-2 text-[11px]'>
                    <button type='button' className='text-primary hover:underline' onClick={() => setNeverSel(new Set(neverSkills.filter((x)=>x.enabled!==false).map((x)=>x.name)))}>全选未禁用</button>
                    <button type='button' className='text-muted-foreground hover:underline' onClick={() => setNeverSel(new Set())}>清空</button>
                    <span className='text-muted-foreground'>已选 {neverSel.size}</span>
                    <Button size='sm' variant='destructive' className='ml-auto h-7 text-[11px]' disabled={!neverSel.size || batchBusy} onClick={batchDisableNever}>{batchBusy ? '禁用中…' : `批量禁用${neverSel.size ? ` (${neverSel.size})` : ''}`}</Button>
                  </div>
                  <div className='flex flex-wrap gap-1.5'>{neverSkills.map((sk) => (
                    <span key={sk.name} className={cn('inline-flex items-center gap-1 rounded-full border px-2 py-1 text-[11px]', neverSel.has(sk.name) ? 'border-primary bg-primary/10 text-foreground' : 'border-border/70 bg-muted/30 text-muted-foreground', sk.enabled===false && 'opacity-50')}>
                      <input type='checkbox' aria-label={`选择 ${skillCn(sk.name)}`} disabled={sk.enabled===false} checked={neverSel.has(sk.name)} onChange={(e)=>setNeverSel((prev)=>{const n=new Set(prev); if(e.target.checked)n.add(sk.name); else n.delete(sk.name); return n})} className='size-3 accent-current' />
                      <button type='button' onClick={() => setDetail(sk)} title={sk.name} className='hover:text-foreground'>{skillCn(sk.name)}{sk.enabled===false ? ' · 已禁用' : ''}</button>
                    </span>))}</div>
                </>) : <p className='text-xs text-muted-foreground'>全部技能都调用过。</p>}
              </CardContent>
            </Card>
          </div>
          <Card>
            <CardHeader className='pb-3'>
              <div className='flex flex-wrap items-center justify-between gap-3'>
                <div>
                  <CardTitle className='text-base'>全部技能（{filteredBuiltins.length} / {allSkills.length}）</CardTitle>
                  <CardDescription>开关真实生效（模型可见性+调用拦截，落盘重启不丢）；调用统计来自真实轨迹，无数据显未调用</CardDescription>
                </div>
                <div className='flex flex-wrap items-center gap-2'>
                  <div className='relative w-full min-w-0 sm:w-52 sm:shrink-0'>
                    <Search className='absolute left-2.5 top-2.5 size-3.5 text-muted-foreground' />
                    <Input
                      className='h-8 pl-8 pr-7 text-xs'
                      placeholder='搜工具名 / 用途…'
                      value={skillQuery}
                      onChange={(e) => { setSkillQuery(e.target.value); if (e.target.value) setShowAllSkills(true) }}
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
                  {showAllSkills && <Button variant='ghost' size='sm' className='h-8 text-xs' onClick={() => setShowAllSkills(false)}>收起</Button>}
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
              {!showAllSkills ? (
                <div className='flex flex-wrap items-center justify-between gap-3 py-1'>
                  <p className='text-xs text-muted-foreground'>{allSkills.length} 张卡片已折叠。搜索可直接定位，或展开查看全部开关 / 详情 / 试调用。</p>
                  <Button variant='outline' size='sm' onClick={() => setShowAllSkills(true)}>展开全部 {allSkills.length} 个</Button>
                </div>
              ) : filteredBuiltins.length ? (
                <div className='grid gap-3 md:grid-cols-2 xl:grid-cols-3'>
                  {filteredBuiltins.map((s) => {
                    const abnormal = skillAbnormal(s)
                    const lastFail = skillLastFailure(s)
                    const lastErr = lastFail ? (String(lastFail.error || '失败（旧记录未保存原因）')) : ''
                    return (
                    <div key={s.name} className={cn('group flex flex-col justify-between rounded-xl border bg-card p-3.5 transition-colors',
                      abnormal ? 'border-rose-500/40' : 'border-border/70 hover:border-primary/40',
                      s.enabled === false && 'opacity-60')}>
                      <div>
                        <div className='flex items-center justify-between gap-2'>
                          <button type='button' className='min-w-0 truncate text-left text-xs font-semibold text-foreground hover:text-primary' onClick={() => setDetail(s)} title='查看详情与最近调用'><SkillName name={s.name} /></button>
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
            {!skills.length && !forgeOpen ? (
              <button type='button' onClick={() => setForgeOpen(true)}
                className='flex w-full items-center gap-2 self-start rounded-xl border bg-card px-4 py-3 text-left text-sm hover:bg-muted/40'>
                <Wrench className='size-4 shrink-0 text-primary' />
                <span className='font-semibold'>自造工具库（SkillForge · 0）</span>
                <span className='min-w-0 flex-1 truncate text-xs text-muted-foreground'>暂无自造工具</span>
                <span className='shrink-0 text-xs text-muted-foreground'>▸ 展开</span>
              </button>
            ) : (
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
                ) : (forgeOpen ? (
                  <div className='rounded-xl border border-dashed bg-muted/15 px-4 py-3 text-xs leading-relaxed text-muted-foreground'>
                    尚未沉淀自定义工具。重复操作满 3 次会在下方提议造工具，确认后打造入库；也可点「去打造」。
                    <button type='button' className='ml-2 font-medium text-primary hover:underline' onClick={() => setForgeOpen(false)}>收起</button>
                  </div>
                ) : (
                  <button type='button' className='w-full rounded-xl border border-dashed bg-muted/15 px-4 py-2 text-left text-xs text-muted-foreground hover:bg-muted/30' onClick={() => setForgeOpen(true)}>
                    暂无自造工具 ▸ 点开说明
                  </button>
                ))}
              </CardContent>
            </Card>
            )}

            {!refs.length && !refsOpen ? (
              <button type='button' onClick={() => setRefsOpen(true)}
                className='flex w-full items-center gap-2 self-start rounded-xl border bg-card px-4 py-3 text-left text-sm hover:bg-muted/40'>
                <Lightbulb className='size-4 shrink-0 text-amber-500' />
                <span className='font-semibold'>自我改进经验池（Self-Improve · 0）</span>
                <span className='min-w-0 flex-1 truncate text-xs text-muted-foreground'>暂无经验沉淀，夜间诊断/质检会自动喂入</span>
                <span className='shrink-0 text-xs text-muted-foreground'>▸ 展开</span>
              </button>
            ) : (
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
                ) : (refsOpen ? (
                  <div className='rounded-xl border border-dashed bg-muted/15 px-4 py-3 text-xs leading-relaxed text-muted-foreground'>
                    暂无经验。夜间自诊断与回复质检报告会自动喂入这里，推理时注入上下文。
                    <button type='button' className='ml-2 font-medium text-primary hover:underline' onClick={() => setRefsOpen(false)}>收起</button>
                  </div>
                ) : (
                  <button type='button' className='w-full rounded-xl border border-dashed bg-muted/15 px-4 py-2 text-left text-xs text-muted-foreground hover:bg-muted/30' onClick={() => setRefsOpen(true)}>
                    暂无经验沉淀 ▸ 夜间诊断/质检会自动喂入
                  </button>
                ))}
              </CardContent>
            </Card>
            )}
          </div>
          {repeatProposals.length > 0 && (
            <Card className='mt-4 border-amber-500/30'>
              <CardHeader className='pb-2'>
                <CardTitle className='text-base'>重复操作提议造工具</CardTitle>
                <CardDescription>同一工具组合在轨迹里出现 ≥3 次，确认后去测试台打造、验收再入库</CardDescription>
              </CardHeader>
              <CardContent className='space-y-2'>
                {repeatProposals.map(([key, v]) => (
                  <div key={key} className='flex flex-wrap items-center gap-2 rounded-lg border bg-muted/20 p-3 text-xs'>
                    <span className='font-mono font-semibold'>{v.tools.join(' → ')}</span>
                    <Badge variant='secondary'>已重复 {v.n} 次</Badge>
                    <span className='min-w-0 flex-1 truncate text-muted-foreground'>{v.sample}</span>
                    <Button size='sm' className='h-7 text-xs' onClick={async () => {
                      if (!(await confirmAsk('打造这个工具？', `把「${v.tools.join(' → ')}」沉淀成一个自造工具，验收通过后入库。`))) return
                      setAskText(`帮我用 forge_skill 写一个小工具，把重复操作「${v.tools.join(' → ')}」封装成一次调用。参考需求：${v.sample.slice(0, 120)}`)
                      setTab('playground')
                    }}>确认打造</Button>
                    <Button size='sm' variant='ghost' className='h-7 text-xs' onClick={() => dismissProposal(key)}>忽略</Button>
                  </div>
                ))}
              </CardContent>
            </Card>
          )}
        </TabsContent>

        {/* Tab 2: 推理轨迹（左列表 + 右完整工具链详情） */}
        <TabsContent value='traces' className='mt-4'>
          <div className='mb-3 flex flex-wrap items-center gap-x-4 gap-y-1 rounded-xl border bg-muted/20 px-3.5 py-2.5 text-xs'>
            <span className='font-semibold'>今日统计</span>
            <span>共 <b className='font-mono'>{todayStats.count ?? 0}</b> 条</span>
            <span className={(todayStats.fail || 0) > 0 ? 'text-rose-500' : ''}>失败 <b className='font-mono'>{todayStats.fail ?? 0}</b> 条</span>
            <span>P50 <b className='font-mono'>{fmtMs(todayStats.p50_ms || 0)}</b></span>
            <span>P90 <b className='font-mono'>{fmtMs(todayStats.p90_ms || 0)}</b></span>
            <span className='text-muted-foreground'>{todayStats._local ? '口径：已加载轨迹中今日（本地 0 点起）' : '口径：Asia/Shanghai 今日 0 点起后端全量，失败=任一工具步失败'}</span>
            {tracesTotal > 0 && <span className='ml-auto text-muted-foreground'>已加载 {traces.length} / 共 {tracesTotal} 条</span>}
          </div>
          {traces.length ? (
            <div className='grid gap-4 lg:grid-cols-12'>
              <Card className='lg:col-span-5'>
                <CardHeader className='pb-2'>
                  <CardTitle className='text-base'>推理记录（{filteredTraces.length} / {traces.length}）</CardTitle>
                  <CardDescription>默认只看失败与慢（≥15秒）；点击或 ↑↓ 切换查看完整调用链</CardDescription>
                  <div className='mt-2 flex flex-wrap gap-1.5'>
                    {([['issues','失败+慢'],['all','全部'],['fail','失败'],['slow','慢≥15s'],['direct','直接回复']] as const).map(([v,label]) => (
                      <button key={v} type='button' onClick={() => setTraceFilter(v)} className={cn('rounded-full border px-2.5 py-1 text-xs', traceFilter===v ? 'border-primary bg-primary text-primary-foreground' : 'border-border/70 text-muted-foreground hover:bg-muted')}>{label} {traceCounts[v]}</button>))}
                  </div>
                  <Input className='mt-2 h-8 text-xs' placeholder='搜提示 / 回复 / 模型 / 会话 / 发送者…' value={traceQuery} onChange={(e)=>setTraceQuery(e.target.value)} />
                  {newTraceCount > 0 && (
                    <button type='button' onClick={refreshTraces} className='mt-2 w-full rounded-lg border border-primary/40 bg-primary/[0.07] px-3 py-1.5 text-xs font-medium text-primary hover:bg-primary/[0.12]'>
                      +{newTraceCount} 条新记录，点击刷新
                    </button>
                  )}
                </CardHeader>
                <CardContent className='max-h-[600px] space-y-1.5 overflow-y-auto pr-2'>
                  {filteredTraces.length ? filteredTraces.map((t, ti) => {
                    const steps = traceSteps(t)
                    const tools = steps.filter((s) => s.tool || s.name).map((s) => s.tool || s.name)
                    const isSel = activeTrace?.id === t.id
                    const dayLabel = traceDayLabel(t.created_at)
                    const showDay = ti === 0 || traceDayLabel(filteredTraces[ti - 1].created_at) !== dayLabel
                    const sender = senderLabel(t)
                    return (
                      <div key={t.id}>
                      {showDay && <div className='sticky top-0 z-[1] -mx-1 bg-card px-1 py-1 text-[11px] font-semibold text-muted-foreground'>{dayLabel}</div>}
                      <button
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
                          <div className='flex min-w-0 items-center gap-1.5'>
                            <Badge variant='outline' className='h-4 shrink-0 px-1.5 text-[10px] uppercase'>{t.source || 'qq'}</Badge>
                            <span className='shrink-0 font-mono text-muted-foreground'>{fmtTime(t.created_at).slice(6)}</span>
                            {sender && <span className='flex min-w-0 items-center gap-1'><QQAvatar id={(t as any).sender_id} name={sender} className='size-4 shrink-0' /><span className='max-w-24 truncate font-medium text-foreground/80'>{sender}</span></span>}
                            {(t as any).conv_key && <span className='max-w-24 truncate text-muted-foreground'>{convLabel((t as any).conv_key)}</span>}
                          </div>
                          <span className={cn('font-mono', durClass(t.duration_ms||0))}>{fmtMs(t.duration_ms || 0)}{traceHasFail(t) ? ' · 失败' : ''}</span>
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
                      </div>
                    )
                  }) : <Empty>当前筛选下没有轨迹，说明最近没有失败或慢的调用。</Empty>}
                  {tracesTotal > traces.length && (
                    <Button variant='outline' size='sm' className='w-full text-xs' disabled={loadingMoreTraces} onClick={loadMoreTraces}>
                      {loadingMoreTraces ? '加载中…' : `加载更多（已加载 ${traces.length} / 共 ${tracesTotal}）`}
                    </Button>
                  )}
                </CardContent>
              </Card>

              <Card className='lg:sticky lg:top-4 lg:col-span-7 lg:self-start'>
                <CardHeader className='sticky top-0 z-10 rounded-t-xl bg-card pb-3'>
                  <div className='flex flex-wrap items-center justify-between gap-2'>
                    <CardTitle className='text-base'>调用链详情</CardTitle>
                    {activeTrace && (
                      <div className='flex items-center gap-2 font-mono text-xs text-muted-foreground'>
                        <Badge variant='secondary'>{activeTrace.source}</Badge>
                        {(activeTrace as any).provider && <Badge variant='outline' title={(activeTrace as any).provider}>{providerLabel(activeTrace)}</Badge>}
                        <span>{fmtTime(activeTrace.created_at)}</span>
                        <span className={durClass(activeTrace.duration_ms||0)}>· {fmtMs(activeTrace.duration_ms || 0)}</span>
                        {senderLabel(activeTrace) && <span className='flex items-center gap-1 font-sans'><QQAvatar id={(activeTrace as any).sender_id} name={senderLabel(activeTrace)} className='size-4' />{senderLabel(activeTrace)}</span>}
                        {traceChatTarget(activeTrace) && <button type='button' className='font-sans text-primary hover:underline' onClick={() => { const target=traceChatTarget(activeTrace); try{ if(target) sessionStorage.setItem('fm-chat-target', JSON.stringify({ ...target, ts: activeTrace.created_at, duration_ms: activeTrace.duration_ms || 0, sender_id: (activeTrace as any).sender_id || '', message_id: (activeTrace as any).message_id || '', prompt: String(activeTrace.prompt || '').slice(0, 200) })) }catch{} window.location.hash='#/chat' }}>去聊天定位</button>}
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
                      {(activeTrace as any).conv_key && <div className='text-[11px] text-muted-foreground'>会话 <span className='font-medium text-foreground'>{convLabel((activeTrace as any).conv_key)}</span> <span className='font-mono opacity-60'>{(activeTrace as any).conv_key}</span></div>}
                      <DurationBar trace={activeTrace} />
                      {(activeTrace as any).final_answer && (() => {
                        const ans = String((activeTrace as any).final_answer)
                        const long = ans.length > 600
                        return (
                        <div className='rounded-xl border border-emerald-500/30 bg-emerald-500/5 p-3.5'>
                          <div className='flex items-center justify-between'>
                            <div className='text-[11px] font-medium text-muted-foreground'>最终回复{long ? `（${ans.length} 字）` : ''}</div>
                            <button type='button' className='text-[11px] text-primary hover:underline' onClick={() => { copyText(ans); toast.success('已复制最终回复') }}>复制</button>
                          </div>
                          <div className={cn('mt-1 break-words text-foreground', long && !answerOpen && 'max-h-40 overflow-hidden [mask-image:linear-gradient(to_bottom,black_70%,transparent)]')}>
                            <TraceMarkdown text={ans} />
                          </div>
                          {long && <button type='button' className='mt-1.5 text-[11px] text-primary hover:underline' onClick={() => setAnswerOpen(!answerOpen)}>{answerOpen ? '收起' : '展开全文'}</button>}
                        </div>)})()}
                      <div className='space-y-2.5'>
                        <div className='text-xs font-semibold text-muted-foreground'>工具执行流水线</div>
                        {(() => {
                          const steps = traceSteps(activeTrace).filter((st:any)=>st.tool||st.name||st.error)
                          if (!steps.length) return <Empty>本次对话未调用外部工具，由模型直接作答</Empty>
                          return steps.map((st, idx) => (
                            <div key={idx} className='rounded-xl border border-border/80 bg-card p-3 text-xs'>
                              <div className='flex items-center justify-between gap-2'>
                                <div className='flex items-center gap-2'>
                                  <span className='flex size-5 items-center justify-center rounded-full bg-primary/12 font-mono text-[10px] font-bold text-primary'>{idx + 1}</span>
                                  <span className='font-mono font-semibold text-foreground'>{st.tool || st.name || 'step'}</span>
                                </div>
                                {st.duration_ms != null && <span className='font-mono text-[11px] text-muted-foreground'>{fmtMs(st.duration_ms)}</span>}
                                {st.ok !== undefined && (
                                  <Badge variant={st.ok ? 'default' : 'destructive'} className='h-4 px-1.5 text-[10px]'>
                                    {st.ok ? '成功' : '失败'}
                                  </Badge>
                                )}
                              </div>
                              {st.args != null && st.args !== '' && (
                                <details className='mt-2'>
                                  <summary className='cursor-pointer select-none text-[11px] font-medium text-primary hover:underline'>工具参数</summary>
                                  <pre className='mt-1.5 max-h-48 overflow-auto whitespace-pre-wrap break-all rounded-md bg-muted/50 p-2 font-mono text-[11px] text-muted-foreground'>
                                    {typeof st.args === 'string' ? st.args : JSON.stringify(st.args, null, 2)}
                                  </pre>
                                </details>
                              )}
                              {(st.preview || st.result_preview || st.result || st.error) && (
                                <div className='mt-2 rounded-md border border-border/50 bg-background p-2 font-mono text-[11px] text-foreground/85 break-all'>
                                  {String(st.preview || st.result_preview || st.result || st.error)}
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
        <TabsContent value='playground' data-fm-playground className='mt-2 grid flex-none h-[calc(100dvh_-_217px_-_env(safe-area-inset-bottom))] min-h-[26rem] grid-rows-[auto_minmax(0,1fr)] gap-2 lg:h-[calc(100dvh_-_287px)] lg:grid-cols-[300px_minmax(0,1fr)] lg:grid-rows-[minmax(0,1fr)] lg:gap-3'>
          <Card data-fm-play-controls className='flex min-h-0 flex-col gap-0 overflow-hidden py-0'>
            <CardHeader className='hidden px-4 pt-3 pb-1.5 lg:block' title='沙盒会话，不发真实群消息、不改全局模型；选群只借人设/风格上下文，历史隔离'>
              <CardTitle className='text-sm'>沙盒交互测试台</CardTitle>
            </CardHeader>
            <CardContent className='flex items-center gap-2 overflow-x-auto px-3 py-2 lg:block lg:min-h-0 lg:flex-1 lg:space-y-2.5 lg:overflow-x-visible lg:overflow-y-auto lg:px-4 lg:py-1 lg:pb-3'>
              <div className='w-36 shrink-0 space-y-1 lg:w-auto lg:space-y-1.5'>
                <div className='hidden text-[11px] font-medium text-muted-foreground lg:block'>模型{askCompare ? ' A' : ''}（单次覆盖）</div>
                <Select value={askModel} onValueChange={setAskModel}>
                  <SelectTrigger className='h-8 w-full text-xs'><SelectValue /></SelectTrigger>
                  <SelectContent>{MODEL_OPTS.map((m) => <SelectItem key={m.v} value={m.v}>{m.label}</SelectItem>)}</SelectContent>
                </Select>
                <label className='flex items-center gap-2 pt-1 text-xs whitespace-nowrap'><Switch checked={askCompare} onCheckedChange={setAskCompare} />双模型对比<span className='hidden lg:inline'>（同句并行）</span></label>
                {askCompare && (
                  <Select value={askModelB} onValueChange={setAskModelB}>
                    <SelectTrigger className='h-8 w-full text-xs'><SelectValue /></SelectTrigger>
                    <SelectContent>{MODEL_OPTS.filter((m) => m.v !== 'default').map((m) => <SelectItem key={m.v} value={m.v}>B：{m.label}</SelectItem>)}</SelectContent>
                  </Select>
                )}
              </div>
              <div className='w-36 shrink-0 space-y-1 lg:w-auto lg:space-y-1.5'>
                <div className='hidden text-[11px] font-medium text-muted-foreground lg:block'>上下文</div>
                <Select value={askCtx} onValueChange={setAskCtx}>
                  <SelectTrigger className='h-8 w-full text-xs'><SelectValue /></SelectTrigger>
                  <SelectContent>
                    <SelectItem value='sandbox'>沙盒私聊（默认）</SelectItem>
                    {Object.entries(convNames).filter(([k]) => k.startsWith('group:')).map(([k, n]) => <SelectItem key={k} value={k}>群：{n}</SelectItem>)}
                    {Object.entries(convNames).filter(([k]) => k.startsWith('private:')).slice(0, 30).map(([k, n]) => <SelectItem key={k} value={k}>私聊：{n}</SelectItem>)}
                  </SelectContent>
                </Select>
              </div>
              <div className='flex shrink-0 flex-nowrap gap-1.5 lg:flex-wrap lg:gap-2'>
                <Select value={askPlat} onValueChange={(v: any) => setAskPlat(v)}>
                  <SelectTrigger className='h-8 w-24 text-xs lg:w-28'><SelectValue /></SelectTrigger>
                  <SelectContent>
                    <SelectItem value='qq'>QQ 渠道</SelectItem>
                    <SelectItem value='matrix'>Matrix 房间</SelectItem>
                  </SelectContent>
                </Select>
                <Select value={askHl} onValueChange={(v: any) => setAskHl(v)}>
                  <SelectTrigger className='h-8 w-28 text-xs lg:w-32'><SelectValue /></SelectTrigger>
                  <SelectContent>
                    <SelectItem value='auto'>拟人：按设定</SelectItem>
                    <SelectItem value='true'>拟人：强制开</SelectItem>
                    <SelectItem value='false'>拟人：强制关</SelectItem>
                  </SelectContent>
                </Select>
                <Button size='sm' variant='outline' className='h-8 shrink-0 text-xs whitespace-nowrap' onClick={clearAsk}>清空重开</Button>
              </div>
              <details className='shrink-0 lg:w-full'>
                <summary className='cursor-pointer list-none rounded-full border border-border/70 px-2.5 py-1 text-[11px] whitespace-nowrap text-muted-foreground select-none hover:text-foreground lg:rounded-none lg:border-0 lg:px-0 lg:py-0.5 lg:text-xs lg:font-medium'>用例库（{4 + askCases.length}）▸</summary>
                <div className='mt-1.5 flex max-w-[78vw] flex-wrap items-center gap-1.5 lg:max-w-none'>
                  <button type='button' className='text-[11px] text-muted-foreground underline' onClick={() => { const t = askText.trim(); if (!t) return toast.warning('先输入一句话再存'); if (!askCases.includes(t)) saveCases([t, ...askCases].slice(0, 30)); toast.success('已存入用例库') }}>存当前输入</button>
                  {[
                    { label: '自我介绍', q: 'fm 你能干嘛' },
                    { label: '实时搜索', q: '帮我查一下今天科技圈大新闻' },
                    { label: '查世界定位', q: 'fm 你现在在哪，吃的啥' },
                    { label: 'B站热榜', q: '看看今天B站热门前3是什么' },
                  ].map((p) => (
                    <button key={p.label} type='button' disabled={asking} onClick={() => runAsk(p.q)}
                      className='rounded-full border border-border/70 bg-muted/40 px-2.5 py-1 text-[11px] text-muted-foreground hover:bg-muted hover:text-foreground disabled:opacity-50'>{p.label}</button>
                  ))}
                  {askCases.map((c) => (
                    <span key={c} className='inline-flex items-center gap-1 rounded-full border border-primary/40 bg-primary/5 px-2.5 py-1 text-[11px]'>
                      <button type='button' disabled={asking} className='max-w-40 truncate hover:underline disabled:opacity-50' title={c} onClick={() => runAsk(c)}>{c}</button>
                      <button type='button' aria-label='删除用例' className='text-muted-foreground hover:text-destructive' onClick={() => saveCases(askCases.filter((x) => x !== c))}>×</button>
                    </span>
                  ))}
                </div>
                <p className='mt-1.5 hidden text-[11px] text-muted-foreground lg:block'>点用例直接重跑；改完功能挨个点一遍就是回归。</p>
              </details>
            </CardContent>
          </Card>

          <Card data-fm-play-chat className='flex min-h-0 flex-col gap-0 overflow-hidden py-0'>
            <CardHeader className='px-3 pt-2.5 pb-1.5 lg:px-4'>
              <div className='flex items-center justify-between gap-2'>
                <CardTitle className='shrink-0 text-sm'>对话{askCompare ? '（双模型对比）' : ''}</CardTitle>
                <Badge variant='outline' className='truncate font-mono text-[11px]'>会话 {askSession} · {askMsgs.filter((m) => m.role === 'user').length} 轮</Badge>
              </div>
            </CardHeader>
            <CardContent className='flex min-h-0 flex-1 flex-col gap-2 px-3 pb-2.5 lg:px-4 lg:pb-3'>
              <div data-fm-play-messages className='flex min-h-0 flex-1 flex-col gap-3 overflow-y-auto rounded-xl border bg-muted/10 p-3'>
                {!askMsgs.length && <div className='m-auto w-full'><Empty>发一句话开始，多轮上下文会保留；清空重开换新会话</Empty></div>}
                {askMsgs.map((m, i) => m.role === 'user' ? (
                  <div key={i} className='flex justify-end'><div className='max-w-[85%] rounded-[24px] bg-[#5e2a35] px-4 py-2.5 text-sm text-white'>{m.text}</div></div>
                ) : (
                  <div key={i} className='flex justify-start'>
                    <div className='w-full max-w-[92%] space-y-2 rounded-[24px] bg-[#1c1c1e] px-4 py-2.5'>
                      <div className='flex flex-wrap items-center gap-1.5 text-[11px] text-muted-foreground'>
                        <Badge variant={m.res?.ok === false || m.res?.error ? 'destructive' : 'default'} className='text-[10px]'>
                          {m.res?.ok === false || m.res?.error ? '失败' : `${fmtMs(m.res?.duration_ms || 0)} · ${shortModel(m.res?.provider || '') || modelLabel(m.modelVal)}`}
                        </Badge>
                        <span>指定：{modelLabel(m.modelVal)}</span>
                        {m.res?.trace_id && <span className='font-mono'>{m.res.trace_id}</span>}
                        <button type='button' className='underline' onClick={async () => { (await copyText(String(m.res?.answer || m.res?.reply || ''))) ? toast.success('已复制回复') : toast.error('复制失败') }}>复制回复</button>
                      </div>
                      {m.res?.error
                        ? <div className='text-xs text-destructive break-all'>{String(m.res.error)}</div>
                        : <TraceMarkdown text={String(m.res?.answer || m.res?.reply || m.res?.text || '（无回复）')} />}
                      {Array.isArray(m.res?.steps) && m.res.steps.filter((st: any) => st.tool).length > 0 && (
                        <div className='space-y-1 border-t pt-2'>
                          <div className='text-[11px] font-medium text-muted-foreground'>步骤时间线（{m.res.steps.filter((st: any) => st.tool).length}）</div>
                          {m.res.steps.filter((st: any) => st.tool).map((st: any, j: number) => (
                            <details key={j} className='rounded-lg bg-muted/30 px-2.5 py-1.5 text-xs'>
                              <summary className='cursor-pointer select-none'>
                                <span className='font-mono'>{st.tool}</span> <SkillName name={st.tool} />
                                <span className={st.ok === false ? 'ml-1.5 text-rose-500' : 'ml-1.5 text-emerald-500'}>{st.ok === false ? '失败' : '成功'}</span>
                                {st.duration_ms != null && <span className='ml-1.5 text-muted-foreground'>{fmtMs(st.duration_ms)}</span>}
                              </summary>
                              {st.args && <pre className='mt-1.5 max-h-40 overflow-auto whitespace-pre-wrap break-all rounded bg-muted/60 p-2 font-mono text-[11px]'>参数 {JSON.stringify(st.args, null, 2)}</pre>}
                              {st.error && <p className='mt-1 break-all text-rose-500'>{String(st.error)}</p>}
                              {st.preview && <pre className='mt-1.5 max-h-40 overflow-auto whitespace-pre-wrap break-all rounded bg-muted/60 p-2 font-mono text-[11px]'>{String(st.preview).slice(0, 2000)}</pre>}
                            </details>
                          ))}
                        </div>
                      )}
                      <details className='text-[11px] text-muted-foreground'>
                        <summary className='cursor-pointer select-none'>原始 JSON</summary>
                        <pre className='mt-1.5 max-h-64 overflow-auto whitespace-pre-wrap break-all rounded bg-muted/50 p-2 font-mono text-[11px]'>{JSON.stringify(m.res, null, 2)}</pre>
                      </details>
                    </div>
                  </div>
                ))}
                {asking && <div className='text-xs text-muted-foreground'>FM 推理中…</div>}
              </div>
              <div className='flex shrink-0 gap-2'>
                <Input
                  className='h-9 min-w-0 flex-1 text-base sm:text-sm'
                  value={askText}
                  onChange={(e) => setAskText(e.target.value)}
                  onKeyDown={(e) => { if (e.key === 'Enter' && !isImeEnter(e) && !asking) runAsk() }}
                  placeholder='输入指令，回车发送…'
                />
                <Button className='h-9 shrink-0' onClick={() => runAsk()} disabled={asking}>
                  <Play className='mr-1 size-4' /> {asking ? '推理中…' : '发送'}
                </Button>
              </div>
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
