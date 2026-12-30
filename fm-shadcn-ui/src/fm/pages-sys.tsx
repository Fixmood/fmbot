import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { toast } from 'sonner'
import { Archive, Bot, Clock, Compass, Cookie, ExternalLink, Globe, Heart, MapPin, Maximize2, MessageSquare, Minus, Moon, Navigation, Play, Plus, QrCode, RefreshCw, RotateCcw, Save, Search, Send, ShieldCheck, Sparkles, Trash2, Tv, Undo2, X, Zap } from 'lucide-react'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { Input } from '@/components/ui/input'
import { Textarea } from '@/components/ui/textarea'
import { cn } from '@/lib/utils'
import { copyText, fmDelete, fmGet, fmPost, fmtTime, relTime } from '@/lib/fm-api'
import { confirmAsk, Empty, ErrorState, go, PageHeader, PageSkeleton, QQAvatar, RefreshStamp } from './app'

/* ── 13. QQ 连接 ── */
export function QQPage() {
  const [st, setSt] = useState<any>({})
  const [ts, setTs] = useState(() => Date.now())
  const [autoRefresh, setAutoRefresh] = useState(false)
  const [zoom, setZoom] = useState(false)

  const [stErr, setStErr] = useState('')
  const loadStatus = useCallback((force?: boolean) => {
    fmGet('/api/v2/qq/status' + (force ? '?force=1' : '')).then((r) => { setSt(r); setStErr('') }).catch((e: any) => setStErr(e.message))
  }, [])

  useEffect(() => { loadStatus() }, [loadStatus])

  useEffect(() => {
    if (!autoRefresh) return
    const timer = setInterval(() => {
      fmPost('/api/v2/qq/refresh', {}).catch(() => {}).finally(() => {
        setTs(Date.now())
        loadStatus(true)
      })
    }, 10000)
    return () => clearInterval(timer)
  }, [autoRefresh, loadStatus])

  const sl = st.snowluma || {}
  const ob = st.onebot || {}
  const bot = st.bot || {}
  const li = st.login_info || {}
  const uin = String(li.user_id || st.uin || '')
  const nick = String(li.nickname || '')
  const scr = st.screen || st.screen_file || {}

  const refreshScreen = async () => {
    try {
      await fmPost('/api/v2/qq/refresh', {})
      setTs(Date.now())
      loadStatus(true)
      toast.success('画面与状态已刷新')
    } catch (e: any) { toast.error('刷新失败：' + e.message) }
  }

  const restartSnowluma = async () => {
    if (!(await confirmAsk('确认重启 Snowluma 客户端？', '将重启整个 QQ 客户端容器，可能需要重新确认登录状态。', true))) return
    try { await fmPost('/api/v2/qq/restart', { target: 'snowluma', confirm: true }); toast.success('已触发重启 Snowluma'); setTimeout(() => loadStatus(true), 3500) }
    catch (e: any) { toast.error('重启失败：' + e.message) }
  }

  const ageSec = typeof scr.age_seconds === 'number' ? Math.round(scr.age_seconds) : null

  const [qzData, setQzData] = useState<any>({ config: {}, history: [], live_msgs: [] })
  const [qzLoading, setQzLoading] = useState(false)
  const [qzTab, setQzTab] = useState<'history' | 'live'>('history')
  const [qzText, setQzText] = useState('')
  const [qzScene, setQzScene] = useState('')
  const [qzSelfie, setQzSelfie] = useState(true)
  const [qzRight, setQzRight] = useState<number>(1)
  const [qzBusy, setQzBusy] = useState(false)

  const loadQzone = useCallback((live?: boolean) => {
    setQzLoading(true)
    fmGet('/api/v2/qzone/status' + (live ? '?live=1' : ''), 25000)
      .then((d) => {
        setQzData(d || {})
        if (live) setQzTab('live')
      })
      .catch((e: any) => toast.error('加载空间状态失败：' + e.message))
      .finally(() => setQzLoading(false))
  }, [])

  useEffect(() => { loadQzone(false) }, [loadQzone])

  const saveQzCfg = async (patch: any) => {
    try {
      const r: any = await fmPost('/api/v2/qzone/config', patch, 15000)
      setQzData((prev: any) => ({ ...prev, config: r.config || prev.config }))
      toast.success('QQ 空间配置已保存')
    } catch (e: any) { toast.error('保存失败：' + e.message) }
  }

  const runQzAuto = async (testPrivate?: boolean) => {
    setQzBusy(true)
    try {
      const r: any = await fmPost('/api/v2/qzone/auto/run', testPrivate ? { ugc_right: 64 } : {}, 95000)
      toast.success((testPrivate ? '测试说说已发(仅自己可见)：' : '已自主营业发一条说说：') + (r.tid || '成功'))
      loadQzone(false)
    } catch (e: any) { toast.error('自主营业执行失败：' + e.message) }
    finally { setQzBusy(false) }
  }

  const publishQzManual = async () => {
    if (!qzText.trim()) { toast.error('请输入说说正文'); return }
    setQzBusy(true)
    try {
      const r: any = await fmPost('/api/v2/qzone/publish', {
        content: qzText.trim(),
        with_selfie: qzSelfie,
        scene_prompt: qzScene.trim(),
        ugc_right: qzRight,
      }, 95000)
      toast.success('说说已发布：' + (r.tid || ''))
      setQzText('')
      setQzScene('')
      loadQzone(false)
    } catch (e: any) { toast.error('发布失败：' + e.message) }
    finally { setQzBusy(false) }
  }

  const deleteQzPost = async (tid: string) => {
    if (!(await confirmAsk('删除这条 QQ 空间说说？', `将调用协议端删除说说 tid=${tid}。`, true))) return
    try {
      await fmPost('/api/v2/qzone/delete', { tid }, 20000)
      toast.success('已删除说说 ' + tid)
      loadQzone(qzTab === 'live')
    } catch (e: any) { toast.error('删除失败：' + e.message) }
  }

  const qCfg = qzData.config || {}
  const qHist: any[] = Array.isArray(qzData.history) ? qzData.history : []
  const qLive: any[] = Array.isArray(qzData.live_msgs) ? qzData.live_msgs : []

  return (
    <div className='space-y-6'>
      {stErr && <ErrorState message={'QQ 状态加载失败：' + stErr} onRetry={() => loadStatus(true)} />}
      {Array.isArray(st.warnings) && st.warnings.length > 0 && (
        <div className='space-y-1 rounded-xl border border-amber-500/40 bg-amber-500/5 px-3 py-2 text-xs text-amber-700 dark:text-amber-400'>
          {st.warnings.map((w: any, i: number) => <div key={i}>{typeof w === 'string' ? w : (w.message || w.text || JSON.stringify(w))}</div>)}
        </div>
      )}
      <PageHeader title='QQ 连接' desc='OneBot v11 通道、Bot 连通性与 Snowluma 桌面实时状态'
        actions={
          <div className='flex flex-wrap items-center gap-2'>
            <Button variant={autoRefresh ? 'default' : 'outline'} size='sm' onClick={() => setAutoRefresh((v) => !v)}>
              {autoRefresh ? '自动刷新中 (10s)' : '自动刷新 (10s)'}
            </Button>
            <Button variant='outline' size='sm' onClick={refreshScreen}><RefreshCw className='mr-1.5 size-3.5' />刷新画面</Button>
            <Button variant='outline' size='sm' onClick={restartSnowluma}><RotateCcw className='mr-1.5 size-3.5' />重启 QQ</Button>
            <Button variant='outline' size='sm' onClick={() => go('ops')} title='重启 Bot 的主入口在日志与运维页'><RotateCcw className='mr-1.5 size-3.5' />重启 Bot（运维页）</Button>
          </div>
        } />
      <div className='grid gap-4 sm:grid-cols-2 lg:grid-cols-4'>
        <Card>
          <CardHeader className='pb-2'><CardTitle className='text-sm font-medium text-muted-foreground'>当前登录 QQ</CardTitle></CardHeader>
          <CardContent className='flex items-center gap-3'>
            <QQAvatar id={uin} name={nick || 'FM'} />
            <div className='min-w-0 flex-1'>
              <div className='flex items-center gap-2'>
                <span className='truncate text-sm font-semibold'>{nick || (uin ? `QQ ${uin}` : '未获取到昵称')}</span>
                <Badge variant={st.logged_in ? 'default' : 'destructive'} className='shrink-0'>{st.logged_in ? '已登录' : '未登录'}</Badge>
              </div>
              <p className='mt-0.5 font-mono text-xs text-muted-foreground'>{uin ? `QQ ${uin}` : '等待获取账号'}</p>
            </div>
          </CardContent>
        </Card>
        <Card>
          <CardHeader className='pb-2'><CardTitle className='text-sm font-medium text-muted-foreground'>Bot 通道</CardTitle></CardHeader>
          <CardContent>
            <div className='flex items-center gap-2'>
              <Badge variant={bot.connected_to_onebot ? 'default' : 'destructive'}>{bot.connected_to_onebot ? '已连通' : '未连通'}</Badge>
              <span className='font-mono text-xs text-muted-foreground'>节点 {(ob.peers || []).length}</span>
            </div>
            <p className='mt-2 truncate font-mono text-xs text-muted-foreground'>{(bot.connections || [])[0] || (ob.peers || [])[0] || '—'}</p>
          </CardContent>
        </Card>
        <Card>
          <CardHeader className='pb-2'><CardTitle className='text-sm font-medium text-muted-foreground'>Snowluma · OneBot</CardTitle></CardHeader>
          <CardContent>
            <div className='flex items-center gap-2'>
              <Badge variant={sl.running ? 'default' : 'destructive'}>{sl.running ? '运行中' : (sl.state || '未知')}</Badge>
              <span className='font-mono text-sm font-semibold'>{ob.ok ? `WS :${ob.port || 3001}` : 'WS 异常'}</span>
            </div>
            <p className='mt-2 text-xs text-muted-foreground'>HTTP :{ob.http_port || 3000} · 重启 {sl.restart_count ?? 0} 次</p>
          </CardContent>
        </Card>
        <Card>
          <CardHeader className='pb-2'><CardTitle className='text-sm font-medium text-muted-foreground'>在线运行时长</CardTitle></CardHeader>
          <CardContent>
            <div className='font-mono text-sm font-semibold'>{sl.started_at_text || '—'}</div>
            <p className='mt-2 truncate text-xs text-muted-foreground'>Bot 启动 {bot.started_at_text ? bot.started_at_text.slice(5, 16) : '—'}</p>
          </CardContent>
        </Card>
      </div>
      <Card>
        <CardHeader className='flex flex-row items-center justify-between gap-4'>
          <div>
            <CardTitle className='text-base'>Snowluma 实时画面</CardTitle>
            <CardDescription>
              {scr.mtime_text ? `抓拍于 ${scr.mtime_text}${ageSec !== null ? `（${ageSec} 秒前）` : ''}` : '用于检查登录状态或扫码登录'}
            </CardDescription>
          </div>
          <Button variant='outline' size='sm' onClick={() => setZoom(true)}><Maximize2 className='mr-1.5 size-3.5' />放大查看</Button>
        </CardHeader>
        <CardContent>
          <img src={`/api/v2/qq/screen?t=${ts}`} alt='QQ Screen' onLoad={() => loadStatus(true)} onClick={() => setZoom(true)}
            className='max-h-[520px] w-full cursor-zoom-in rounded-lg border bg-black object-contain' />
        </CardContent>
      </Card>

      <Card>
        <CardHeader className='flex flex-row flex-wrap items-center justify-between gap-3'>
          <div>
            <CardTitle className='text-base'>QQ 空间与自主营业</CardTitle>
            <CardDescription>
              {(qCfg.schedule_mode || 'routine') === 'routine'
                ? `生活四时段随机发（早起/午逛/晚饭/睡前各1张）· 今日已发 ${qCfg.today_count ?? 0} 条`
                : `固定间隔轮询模式 · 今日已发 ${qCfg.today_count ?? 0}${Number(qCfg.daily_limit ?? 0) > 0 ? `/${qCfg.daily_limit}` : ' 条（不限次数）'}`}
              {qCfg.last_error ? ` · 最近错误：${qCfg.last_error}` : ''}
            </CardDescription>
          </div>
          <div className='flex flex-wrap items-center gap-2'>
            <Button variant={qCfg.auto_enabled ? 'default' : 'outline'} size='sm'
              onClick={() => saveQzCfg({ auto_enabled: !qCfg.auto_enabled })}>
              {qCfg.auto_enabled ? '自主营业：已开启' : '自主营业：已暂停'}
            </Button>
            <Button variant='outline' size='sm' disabled={qzBusy} onClick={() => runQzAuto(false)}>
              <Sparkles className='mr-1.5 size-3.5' />{qzBusy ? '生成/发布中…' : '立即自主营业一条'}
            </Button>
            <Button variant='outline' size='sm' disabled={qzLoading} onClick={() => loadQzone(true)}>
              <RefreshCw className='mr-1.5 size-3.5' />拉取空间线上动态
            </Button>
          </div>
        </CardHeader>
        <CardContent className='space-y-4'>
          <div className='grid gap-3 rounded-lg border bg-muted/30 p-3 sm:grid-cols-2 lg:grid-cols-4'>
            <div className='space-y-1'>
              <div className='text-xs text-muted-foreground'>营业节奏</div>
              <select className='h-8 w-full rounded-md border bg-background px-2 text-xs'
                value={qCfg.schedule_mode || 'routine'}
                onChange={(e) => saveQzCfg({ schedule_mode: e.target.value })}>
                <option value='routine'>生活四时段（随机时刻）</option>
                <option value='interval'>固定间隔轮询</option>
              </select>
            </div>
            {(qCfg.schedule_mode || 'routine') === 'interval' ? (
              <>
                <div className='space-y-1'>
                  <div className='text-xs text-muted-foreground'>每日上限</div>
                  <select className='h-8 w-full rounded-md border bg-background px-2 text-xs'
                    value={qCfg.daily_limit ?? 0}
                    onChange={(e) => saveQzCfg({ daily_limit: Number(e.target.value) })}>
                    <option value={0}>不限次数</option>
                    {[1, 2, 3, 5, 10].map((n) => <option key={n} value={n}>{n} 条/天</option>)}
                  </select>
                </div>
                <div className='space-y-1'>
                  <div className='text-xs text-muted-foreground'>营业最小间隔</div>
                  <select className='h-8 w-full rounded-md border bg-background px-2 text-xs'
                    value={qCfg.cooldown_sec ?? 1800}
                    onChange={(e) => saveQzCfg({ cooldown_sec: Number(e.target.value) })}>
                    <option value={600}>10 分钟</option>
                    <option value={1800}>30 分钟（活跃）</option>
                    <option value={3600}>1 小时</option>
                    <option value={7200}>2 小时</option>
                    <option value={14400}>4 小时</option>
                    <option value={21600}>6 小时</option>
                  </select>
                </div>
              </>
            ) : (
              <div className='space-y-1 sm:col-span-1 lg:col-span-1'>
                <div className='text-xs text-muted-foreground'>手动触发限制</div>
                <div className='flex h-8 items-center rounded-md border bg-background/60 px-2.5 text-xs text-muted-foreground'>
                  手动/群聊发说说不限次数
                </div>
              </div>
            )}
            <div className='space-y-1'>
              <div className='text-xs text-muted-foreground'>默认可见权限</div>
              <select className='h-8 w-full rounded-md border bg-background px-2 text-xs'
                value={qCfg.ugc_right ?? 1}
                onChange={(e) => saveQzCfg({ ugc_right: Number(e.target.value) })}>
                <option value={1}>所有人可见</option>
                <option value={4}>仅好友可见</option>
                <option value={64}>仅自己可见</option>
              </select>
            </div>
            <div className='space-y-1'>
              <div className='text-xs text-muted-foreground'>自主营业带图自拍</div>
              <Button variant={qCfg.with_selfie !== false ? 'secondary' : 'outline'} size='sm' className='h-8 w-full text-xs'
                onClick={() => saveQzCfg({ with_selfie: qCfg.with_selfie === false })}>
                {qCfg.with_selfie !== false ? 'Codex 换装照 + 纯随手拍' : '仅发纯文字说说'}
              </Button>
            </div>
          </div>
          {(qCfg.schedule_mode || 'routine') === 'routine' && Array.isArray(qCfg.routine_slots) && qCfg.routine_slots.length > 0 && (
            <div className='grid gap-2 sm:grid-cols-2 lg:grid-cols-4'>
              {qCfg.routine_slots.map((sl: any) => (
                <div key={sl.id} className='flex items-center justify-between gap-2 rounded-lg border bg-background/80 px-3 py-2 text-xs'>
                  <div className='min-w-0'>
                    <div className='truncate font-medium'>{sl.icon} {sl.label}</div>
                    <div className='truncate font-mono text-[11px] text-muted-foreground'>{sl.window} · 抽定 {sl.target_time}</div>
                  </div>
                  <Badge variant={sl.status === 'done' ? 'default' : sl.status === 'active' ? 'secondary' : 'outline'} className='shrink-0 text-[10px]'>
                    {sl.status === 'done' ? `已发 ${sl.done_at || ''}` : sl.status === 'active' ? '待触发' : sl.status === 'passed' ? '已过窗' : '未到'}
                  </Badge>
                </div>
              ))}
            </div>
          )}

          <div className='space-y-2 rounded-lg border p-3'>
            <div className='text-xs font-medium text-muted-foreground'>手写发布说说（支持仅自己可见测试或随手配一张 FM 人物照）</div>
            <Textarea rows={2} placeholder='想让 FM 发什么说说？'
              value={qzText} onChange={(e) => setQzText(e.target.value)} />
            <div className='flex flex-wrap items-center gap-2'>
              <Input className='h-8 min-w-[220px] flex-1 text-xs'
                placeholder='自拍场景（可选，留空自动）'
                value={qzScene} onChange={(e) => setQzScene(e.target.value)} />
              <Button variant={qzSelfie ? 'secondary' : 'outline'} size='sm' onClick={() => setQzSelfie((v) => !v)}>
                {qzSelfie ? '带 FM 自拍图' : '纯文字'}
              </Button>
              <select className='h-8 rounded-md border bg-background px-2 text-xs'
                value={qzRight} onChange={(e) => setQzRight(Number(e.target.value))}>
                <option value={1}>公开</option>
                <option value={4}>好友可见</option>
                <option value={64}>仅自己可见</option>
              </select>
              <Button size='sm' disabled={qzBusy} onClick={publishQzManual}>
                <Send className='mr-1.5 size-3.5' />{qzBusy ? '处理中…' : '立即发说说'}
              </Button>
            </div>
          </div>

          <div className='flex items-center gap-2 border-b pb-2'>
            <Button size='sm' variant={qzTab === 'history' ? 'default' : 'ghost'} onClick={() => setQzTab('history')}>
              本地发布手账 ({qHist.length})
            </Button>
            <Button size='sm' variant={qzTab === 'live' ? 'default' : 'ghost'} onClick={() => { setQzTab('live'); if (!qLive.length) loadQzone(true) }}>
              空间线上说说 ({qLive.length})
            </Button>
            {qzData.live_error ? <span className='text-xs text-destructive'>{qzData.live_error}</span> : null}
          </div>

          {qzTab === 'history' ? (
            qHist.length === 0 ? <Empty>还没有本地发布记录（用上方工具或找 FM 聊天发一条就会记在这里）</Empty> : (
              <div className='grid gap-3 md:grid-cols-2'>
                {qHist.map((item) => (
                  <div key={item.tid} className='flex gap-3 rounded-lg border p-3'>
                    {item.image_file ? (
                      <img src={`/api/v2/qzone/img?file=${encodeURIComponent(item.image_file)}`} alt=''
                        className='size-20 shrink-0 rounded-md border object-cover' />
                    ) : null}
                    <div className='min-w-0 flex-1 space-y-1'>
                      <div className='flex items-center justify-between gap-2'>
                        <div className='flex flex-wrap items-center gap-1.5'>
                          <Badge variant='outline' className='text-[10px]'>{item.source === 'auto' ? '自主营业' : (item.source === 'admin' ? '后台发布' : '对话指令')}</Badge>
                          <Badge variant='secondary' className='text-[10px]'>{item.ugc_right === 64 ? '仅自己' : (item.ugc_right === 4 ? '好友可见' : '公开')}</Badge>
                          {item.location ? <span className='text-[11px] text-muted-foreground'>{item.location}</span> : null}
                        </div>
                        <Button size='icon' variant='ghost' className='size-6 text-muted-foreground hover:text-destructive'
                          onClick={() => deleteQzPost(item.tid)}>
                          <Trash2 className='size-3.5' />
                        </Button>
                      </div>
                      <p className='text-sm leading-snug'>{item.content}</p>
                      <p className='font-mono text-[11px] text-muted-foreground'>{item.time_str} · tid {item.tid}</p>
                    </div>
                  </div>
                ))}
              </div>
            )
          ) : (
            qLive.length === 0 ? <Empty>点右上角「拉取空间线上动态」读取 FM 真实 QQ 空间说说</Empty> : (
              <div className='grid gap-3 md:grid-cols-2'>
                {qLive.map((m) => (
                  <div key={m.tid} className='flex gap-3 rounded-lg border p-3'>
                    {Array.isArray(m.images) && m.images[0] ? (
                      <img src={m.images[0]} alt='' className='size-20 shrink-0 rounded-md border object-cover' />
                    ) : null}
                    <div className='min-w-0 flex-1 space-y-1'>
                      <div className='flex items-center justify-between gap-2'>
                        <div className='flex items-center gap-1.5'>
                          {m.is_private ? <Badge variant='secondary' className='text-[10px]'>仅自己</Badge> : <Badge variant='outline' className='text-[10px]'>可见</Badge>}
                          <span className='text-[11px] text-muted-foreground'>评论 {m.comment_num ?? 0}</span>
                        </div>
                        <Button size='icon' variant='ghost' className='size-6 text-muted-foreground hover:text-destructive'
                          onClick={() => deleteQzPost(m.tid)}>
                          <Trash2 className='size-3.5' />
                        </Button>
                      </div>
                      <p className='text-sm leading-snug'>{m.content}</p>
                      <p className='font-mono text-[11px] text-muted-foreground'>{m.time ? fmtTime(m.time) : ''} · tid {m.tid}</p>
                    </div>
                  </div>
                ))}
              </div>
            )
          )}
        </CardContent>
      </Card>

      {zoom && (
        <div onClick={() => setZoom(false)} className='fixed inset-0 z-50 flex items-center justify-center bg-black/80 p-4'>
          <div onClick={(e) => e.stopPropagation()} className='relative max-h-[92vh] max-w-[92vw]'>
            <Button size='icon' variant='secondary' onClick={() => setZoom(false)} className='absolute right-3 top-3 z-10 size-8 rounded-full'>
              <X className='size-4' />
            </Button>
            <img src={`/api/v2/qq/screen?t=${ts}`} alt='QQ Screen Full' className='max-h-[90vh] max-w-[90vw] rounded-lg border bg-black object-contain' />
          </div>
        </div>
      )}
    </div>
  )
}

/* ── 14. 配置中心 ── */
export function ConfigPage() {
  const [toml, setToml] = useState('')
  const [origToml, setOrigToml] = useState('')
  const [meta, setMeta] = useState<any>({})
  const [prefix, setPrefix] = useState<any>({})
  const [customPrefix, setCustomPrefix] = useState('')
  const editorRef = useRef<HTMLTextAreaElement | null>(null)

  const [cfgErr, setCfgErr] = useState('')
  const [saveBusy, setSaveBusy] = useState(false)
  const [hot, setHot] = useState<any>({ reply_prefix: '', trigger_sensitivity: 'normal', reply_timeout_sec: 1800, log_level: 'info' })
  const [nightlyOn, setNightlyOn] = useState(true)
  const [quotaAlert, setQuotaAlert] = useState<any>({ warn_pct: 60, danger_pct: 20 })
  const [hotBusy, setHotBusy] = useState(false)
  const saveHot = async (patch: any) => {
    setHotBusy(true)
    try {
      const r: any = await fmPost('/api/v2/config/hot', patch)
      if (r?.config) setHot(r.config)
      if (r?.quota_alert) setQuotaAlert(r.quota_alert)
      if (typeof r?.nightly_enabled === 'boolean') setNightlyOn(r.nightly_enabled)
      toast.success('已热生效')
    } catch (e: any) { toast.error('保存失败：' + e.message) } finally { setHotBusy(false) }
  }
  const loadAll = useCallback(() => {
    fmGet('/api/v2/config/toml').then((r) => {
      const content = r.content || ''
      setToml(content)
      setOrigToml(content)
      setMeta(r); setCfgErr('')
    }).catch((e: any) => setCfgErr(e.message))
    fmGet('/api/v2/config/hot').then((r) => {
      if (r?.config) setHot(r.config)
      if (r?.quota_alert) setQuotaAlert(r.quota_alert)
      if (typeof r?.nightly_enabled === 'boolean') setNightlyOn(r.nightly_enabled)
    }).catch(() => {})
    fmGet('/api/v2/prefix').then((r) => {
      setPrefix(r)
      if (r?.prefix && r.prefix !== '<none>') setCustomPrefix(String(r.prefix))
    }).catch((e: any) => toast.error('前缀加载失败：' + e.message))
  }, [])

  useEffect(() => { loadAll() }, [loadAll])

  const dirty = toml !== origToml
  const sections = useMemo(() => {
    const out: Array<{ label: string; idx: number }> = []
    let pos = 0
    for (const line of toml.split('\n')) {
      const m = line.match(/^\[([a-zA-Z0-9_.-]+)\]\s*$/)
      if (m && !m[1].includes('.')) out.push({ label: `[${m[1]}]`, idx: pos })
      pos += line.length + 1
    }
    return out
  }, [toml])

  const jumpTo = (idx: number, label: string) => {
    const el = editorRef.current
    if (!el) return
    el.focus()
    el.setSelectionRange(idx, idx + label.length)
    const linesBefore = toml.slice(0, idx).split('\n').length - 1
    el.scrollTop = Math.max(0, linesBefore * 20 - 40)
  }

  const readonly = !!meta.readonly || toml.includes('***masked***')
  const saveToml = async () => {
    if (readonly) return toast.error('只读账号看到的是脱敏配置，不能保存')
    if (saveBusy) return
    if (!(await confirmAsk('确认保存 config.toml？', '保存前自动备份原文件并做 TOML 语法校验。'))) return
    setSaveBusy(true)
    try {
      await fmPost('/api/v2/config/toml', { content: toml })
      toast.success('配置已保存并备份')
      loadAll()
    } catch (e: any) { toast.error('保存失败：' + e.message) } finally { setSaveBusy(false) }
  }
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => { if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 's') { e.preventDefault(); saveToml() } }
    const onBefore = (e: BeforeUnloadEvent) => { if (dirty) { e.preventDefault() } }
    window.addEventListener('keydown', onKey); window.addEventListener('beforeunload', onBefore)
    return () => { window.removeEventListener('keydown', onKey); window.removeEventListener('beforeunload', onBefore) }
  })

  const backupNow = async () => {
    try {
      await fmPost('/api/v2/ops/config-backup', {})
      toast.success('已备份当前 config.toml')
      loadAll()
    } catch (e: any) { toast.error('备份失败：' + e.message) }
  }

  const setPrefixText = async () => {
    const text = customPrefix.trim()
    if (!text) { toast.error('请先输入前缀内容'); return }
    try {
      await fmPost('/api/v2/prefix', { action: 'set', text })
      setPrefix(await fmGet('/api/v2/prefix').catch(() => prefix))
      toast.success(`已设置前缀「${text}」（重启生效）`)
    } catch (e: any) { toast.error('设置失败：' + e.message) }
  }

  const backups: any[] = Array.isArray(meta.backups) ? meta.backups : []

  return (
    <div className='space-y-6'>
      <PageHeader title='配置中心' desc='在线编辑 config.toml（自动备份校验）及回复前缀管理'
        actions={
          <div className='flex flex-wrap items-center gap-2'>
            <Button variant='outline' size='sm' onClick={backupNow}><Archive className='mr-1.5 size-3.5' />立即备份</Button>
            {dirty && (
              <Button variant='outline' size='sm' onClick={() => setToml(origToml)}><Undo2 className='mr-1.5 size-3.5' />还原修改</Button>
            )}
            <Button size='sm' disabled={readonly || saveBusy} onClick={saveToml}><Save className='mr-1.5 size-3.5' />{readonly ? '只读脱敏' : saveBusy ? '保存中…' : dirty ? '保存更改 *' : '保存配置'}</Button>
          </div>
        } />
      <Card>
        <CardHeader className='pb-2'>
          <CardTitle className='text-base'>常用配置（热生效）</CardTitle>
          <CardDescription>改完下一条消息就生效，不用重启 Bot</CardDescription>
        </CardHeader>
        <CardContent className='grid gap-4 sm:grid-cols-2 lg:grid-cols-3'>
          <label className='space-y-1.5 text-sm'>
            <span className='font-medium'>回复前缀</span>
            <span className='flex gap-2'>
              <Input value={hot.reply_prefix || ''} onChange={(e) => setHot({ ...hot, reply_prefix: e.target.value })} placeholder='留空=无前缀' className='h-8 text-xs' />
              <Button size='sm' disabled={hotBusy} onClick={() => saveHot({ reply_prefix: hot.reply_prefix || '' })}>保存</Button>
            </span>
            <span className='block text-xs text-muted-foreground'>每条 FM 回复开头自动带上</span>
          </label>
          <label className='space-y-1.5 text-sm'>
            <span className='font-medium'>触发敏感度</span>
            <select value={hot.trigger_sensitivity || 'normal'} disabled={hotBusy}
              onChange={(e) => { setHot({ ...hot, trigger_sensitivity: e.target.value }); saveHot({ trigger_sensitivity: e.target.value }) }}
              className='h-8 w-full rounded-md border bg-background px-2 text-xs'>
              <option value='low'>低：只认 @FM / 触发词 / 引用</option>
              <option value='normal'>中：句首喊 FM 也触发</option>
              <option value='high'>高：句中提到 FM 也触发</option>
            </select>
            <span className='block text-xs text-muted-foreground'>群里喊名字要多灵敏</span>
          </label>
          <label className='space-y-1.5 text-sm'>
            <span className='font-medium'>回复超时（秒）</span>
            <span className='flex gap-2'>
              <Input type='number' min={60} max={3600} value={hot.reply_timeout_sec ?? 1800}
                onChange={(e) => setHot({ ...hot, reply_timeout_sec: Number(e.target.value) })} className='h-8 text-xs' />
              <Button size='sm' disabled={hotBusy} onClick={() => saveHot({ reply_timeout_sec: hot.reply_timeout_sec })}>保存</Button>
            </span>
            <span className='block text-xs text-muted-foreground'>单轮任务最长跑多久（60–3600）</span>
          </label>
          <label className='space-y-1.5 text-sm'>
            <span className='font-medium'>日志级别</span>
            <select value={hot.log_level || 'info'} disabled={hotBusy}
              onChange={(e) => { setHot({ ...hot, log_level: e.target.value }); saveHot({ log_level: e.target.value }) }}
              className='h-8 w-full rounded-md border bg-background px-2 text-xs'>
              <option value='debug'>debug（最详细）</option>
              <option value='info'>info</option>
              <option value='warning'>warning</option>
              <option value='error'>error（只报错）</option>
            </select>
            <span className='block text-xs text-muted-foreground'>运维页日志的详细程度</span>
          </label>
          <div className='space-y-1.5 text-sm'>
            <span className='font-medium'>额度告警阈值（剩余 %）</span>
            <span className='flex items-center gap-2'>
              <Input type='number' min={2} max={99} value={quotaAlert.warn_pct ?? 60} aria-label='告警阈值'
                onChange={(e) => setQuotaAlert({ ...quotaAlert, warn_pct: Number(e.target.value) })} className='h-8 w-20 text-xs' />
              <span className='text-xs text-muted-foreground'>告警</span>
              <Input type='number' min={1} max={98} value={quotaAlert.danger_pct ?? 20} aria-label='危险阈值'
                onChange={(e) => setQuotaAlert({ ...quotaAlert, danger_pct: Number(e.target.value) })} className='h-8 w-20 text-xs' />
              <span className='text-xs text-muted-foreground'>危险</span>
              <Button size='sm' disabled={hotBusy} onClick={() => {
                if (!(Number(quotaAlert.danger_pct) < Number(quotaAlert.warn_pct))) return toast.error('危险阈值必须小于告警阈值')
                saveHot({ quota_alert: { warn_pct: Number(quotaAlert.warn_pct), danger_pct: Number(quotaAlert.danger_pct) } })
              }}>保存</Button>
            </span>
            <span className='block text-xs text-muted-foreground'>剩余额度低于告警值进通知/概览告警，低于危险值标红；默认 60/20。周配额长期约 39% 常挂时可把告警调到 35。</span>
          </div>
          <div className='space-y-1.5 text-sm'>
            <span className='font-medium'>夜间任务总开关</span>
            <span className='flex items-center gap-2'>
              <span className={nightlyOn ? 'text-emerald-600 dark:text-emerald-400' : 'text-muted-foreground'}>{nightlyOn ? '已开启' : '已关闭'}</span>
              <Button size='sm' variant='outline' onClick={() => go('models')}>去模型页管理分项开关</Button>
            </span>
            <span className='block text-xs text-muted-foreground'>03:40 记忆整理/诊断/质检等；总开关由模型页夜间任务分项开关派生，此处只显示状态</span>
          </div>
        </CardContent>
      </Card>
      <Card>
        <CardContent className='flex flex-wrap items-center justify-between gap-4 pt-6'>
          <div>
            <div className='flex items-center gap-2 text-sm font-medium'>
              回复前缀控制（旧文件方式）
              <Badge variant={prefix.enabled && prefix.prefix !== '<none>' ? 'default' : 'secondary'}>{prefix.enabled && prefix.prefix !== '<none>' ? `已开启：${prefix.prefix}` : '已关闭（无前缀）'}</Badge>
            </div>
            <div className='mt-1 text-xs text-muted-foreground'>修改后需重启 Bot 才会应用到实际回复（重启主入口在日志与运维页）</div>
          </div>
          <div className='flex flex-wrap items-center gap-2'>
            <Input value={customPrefix} onChange={(e) => setCustomPrefix(e.target.value)} placeholder='自定义前缀…' className='h-8 w-full min-w-0 text-xs sm:w-40' />
            <Button variant='outline' size='sm' onClick={setPrefixText}>设为前缀</Button>
            <Button variant='outline' size='sm' onClick={async () => { await fmPost('/api/v2/prefix', { action: 'off' }); setPrefix(await fmGet('/api/v2/prefix').catch(() => prefix)); toast.success('已关闭前缀（重启生效）') }}>关闭前缀</Button>
            <Button variant='outline' size='sm' onClick={async () => { await fmPost('/api/v2/prefix', { action: 'reset' }); setPrefix(await fmGet('/api/v2/prefix').catch(() => prefix)); toast.success('已恢复默认（重启生效）') }}>恢复默认</Button>
            <Button size='sm' onClick={() => go('ops')}>去运维页重启生效</Button>
          </div>
        </CardContent>
      </Card>
      <details className='rounded-xl border bg-card'>
        <summary className='cursor-pointer px-4 py-3 text-sm font-medium'>config.toml 原始文件（高级，密钥已打码）{dirty ? ' · 有未保存修改' : ''}</summary>
      <Card className='border-0 shadow-none'>
        <CardHeader className='space-y-3 pb-3'>
          <div className='flex flex-wrap items-center justify-between gap-2'>
            <div className='flex flex-wrap items-center gap-2'>
              <CardTitle className='text-base font-mono'>config.toml</CardTitle>
              <Badge variant={readonly ? 'secondary' : meta.valid === false ? 'destructive' : 'outline'}>{readonly ? '只读脱敏视图' : meta.valid === false ? '语法异常' : 'TOML 合法'}</Badge>
              {dirty && <Badge variant='default'>有未保存修改</Badge>}
            </div>
            <div className='font-mono text-xs text-muted-foreground'>
              {toml.split('\n').length} 行 · {meta.bytes ? `${meta.bytes} B` : ''}{meta.mtime_text ? ` · 更新于 ${meta.mtime_text}` : ''}
            </div>
          </div>
          {sections.length > 0 && (
            <div className='flex flex-wrap items-center gap-1.5'>
              <span className='mr-1 text-xs text-muted-foreground'>快速定位：</span>
              {sections.map((s) => (
                <button key={s.label + s.idx} type='button' onClick={() => jumpTo(s.idx, s.label)}
                  className='rounded-md border bg-muted/40 px-2 py-0.5 font-mono text-xs text-muted-foreground transition-colors hover:bg-muted hover:text-foreground'>
                  {s.label}
                </button>
              ))}
            </div>
          )}
        </CardHeader>
        <CardContent>
          {cfgErr && <ErrorState message={'配置加载失败：' + cfgErr} onRetry={loadAll} />}
          {readonly && <div className='mb-2 rounded-lg border border-amber-500/30 bg-amber-500/5 px-3 py-2 text-xs text-amber-700 dark:text-amber-400'>当前为只读账号，密钥已脱敏（***masked***），编辑已禁用，避免覆盖真实配置。Ctrl+S 保存（管理员）。</div>}
          <Textarea ref={editorRef} value={toml} readOnly={readonly} onChange={(e) => setToml(e.target.value)} className='min-h-[480px] font-mono text-xs leading-relaxed' />
        </CardContent>
      </Card>
      </details>
      {backups.length > 0 && (
        <Card>
          <CardHeader className='pb-2'>
            <CardTitle className='text-sm font-medium'>近期配置备份 ({backups.length})</CardTitle>
            <CardDescription>每次保存或手动备份均会自动保留历史快照</CardDescription>
          </CardHeader>
          <CardContent className='divide-y'>
            {backups.slice(0, 8).map((b: any, i: number) => (
              <div key={i} className='flex items-center justify-between py-2 font-mono text-xs'>
                <span className='truncate pr-3'>{typeof b === 'string' ? b : (b.name || b.file || b.path || 'backup')}</span>
                <span className='shrink-0 text-muted-foreground'>
                  {typeof b === 'object' && b ? [b.mtime_text, b.size ? `${b.size} B` : ''].filter(Boolean).join(' · ') : ''}
                </span>
              </div>
            ))}
          </CardContent>
        </Card>
      )}
    </div>
  )
}

/* ── 15. 日志与运维 ── */
export function OpsPage() {
  const [data, setData] = useState<any>(null)
  const [errFilter, setErrFilter] = useState<'all' | 'err' | 'slow'>('all')
  const [logGrep, setLogGrep] = useState('')
  const [logLoading, setLogLoading] = useState(false)

  const [partErr, setPartErr] = useState<string[]>([])
  const [loadedAt, setLoadedAt] = useState(0)
  const [opsBusy, setOpsBusy] = useState('')
  const load = useCallback(async (grepVal = '') => {
    const logPath = '/api/v2/ops/logs?tail=80' + (grepVal.trim() ? '&grep=' + encodeURIComponent(grepVal.trim()) : '')
    const fails: string[] = []
    const [logs, errs, ops, baks, audit] = await Promise.all([
      fmGet(logPath).catch((e: any) => { fails.push('日志：' + e.message); return { lines: [] } }),
      fmGet('/api/errors/stats').catch((e: any) => { fails.push('异常：' + e.message); return { items: [] } }),
      fmGet('/api/v2/ops/stats?wait=1', 30000).catch((e: any) => { fails.push('运维统计：' + e.message); return {} }),
      fmGet('/api/v2/backup/list').catch((e: any) => { fails.push('备份：' + e.message); return { items: [] } }),
      fmGet('/api/v2/ops/audit').catch((e: any) => { fails.push('自查：' + e.message); return null }),
    ])
    setPartErr(fails); setLoadedAt(Date.now())
    setData({
      logs: logs.lines || logs.items || [],
      logContainer: logs.container || 'fmbot.service',
      errs: errs.items || errs.recent || [],
      host: ops.host || {},
      containers: ops.containers || [],
      cacheAge: ops.cache_age_seconds ?? ops.age_seconds,
      cached: ops.cached,
      baks: baks.items || baks.backups || [],
      audit,
    })
  }, [])

  useEffect(() => { load() }, [load])

  const refreshLogs = async () => {
    setLogLoading(true)
    try {
      const logPath = '/api/v2/ops/logs?tail=80' + (logGrep.trim() ? '&grep=' + encodeURIComponent(logGrep.trim()) : '')
      const logs = await fmGet(logPath)
      setData((prev: any) => prev ? { ...prev, logs: logs.lines || logs.items || [], logContainer: logs.container || 'fmbot.service' } : prev)
    } catch (e: any) { toast.error('日志刷新失败：' + e.message) }
    finally { setLogLoading(false) }
  }

  if (!data) return <PageSkeleton variant='cards' />
  const { host, containers, errs, baks, logs, logContainer } = data
  const memPct = Number(host?.mem?.used_percent || 0)
  const load1 = Number(host?.load?.['1m'] || 0)
  const cores = Number(host?.cpu_count || 4)
  const cpuPct = Math.min(100, Math.round((load1 / cores) * 100))
  const disk = host?.disk?.['/'] || {}
  const diskPct = Number(disk.percent ?? disk.used_percent ?? 0)
  const diskSub = disk.free_human
    ? `可用 ${disk.free_human} / 共 ${disk.total_human || '—'}`
    : `${disk.used_human || '—'} / ${disk.total_human || '—'}`

  const filteredErrs = errs.filter((e: any) => {
    if (errFilter === 'slow') return e.component === 'slow'
    if (errFilter === 'err') return e.component !== 'slow'
    return true
  })

  return (
    <div className='space-y-6'>
      <PageHeader title='日志与运维' desc='宿主机资源监控、容器状态、异常追踪与数据库备份'
        actions={
          <div className='flex flex-wrap items-center gap-2'>
            <RefreshStamp at={loadedAt} onRefresh={() => load(logGrep)} />
            <Button variant='outline' size='sm' onClick={() => load(logGrep)}><RefreshCw className='mr-1.5 size-3.5' />刷新全部</Button>
            <Button variant='outline' size='sm' disabled={opsBusy === 'backup'} onClick={async () => { setOpsBusy('backup'); try { await fmPost('/api/v2/backup/create', { db: 'all' }); toast.success('bot + domain 备份创建成功'); load(logGrep) } catch (e: any) { toast.error('备份失败：' + e.message) } finally { setOpsBusy('') } }}>{opsBusy === 'backup' ? '备份中…' : '立即备份'}</Button>
            <Button variant='destructive' size='sm' disabled={opsBusy === 'restart'} onClick={async () => { if (await confirmAsk('重启 FM Bot 服务？', '群消息将短暂离线几秒。', true)) { setOpsBusy('restart'); try { await fmPost('/api/v2/deploy/act', { target: 'fmbot', action: 'restart' }); toast.success('已触发重启') } catch (e: any) { toast.error('重启失败：' + e.message) } finally { setOpsBusy('') } } }}>重启 Bot</Button>
          </div>
        } />
            {partErr.length > 0 && <div className='rounded-xl border border-amber-500/40 bg-amber-500/5 px-3 py-2 text-xs text-amber-700 dark:text-amber-400'>部分数据加载失败（显示可能不完整）：{partErr.join('；')}</div>}
      {(data.cached || data.cacheAge != null) && <div className='text-xs text-muted-foreground'>运维统计{data.cached ? '来自缓存' : ''}{data.cacheAge != null ? `，缓存年龄 ${Math.round(Number(data.cacheAge))} 秒` : ''}，点「刷新全部」强制更新。</div>}
      {data.audit && (
        <Card>
          <CardHeader className='flex flex-row flex-wrap items-center justify-between gap-2 pb-2'>
            <div className='flex items-center gap-2'>
              <CardTitle className='text-base'>FM 每日自查与哨兵健康</CardTitle>
              {(data.audit.sentinel_alerts || []).length === 0
                ? <Badge variant='secondary' className='bg-emerald-500/15 text-emerald-700 dark:text-emerald-400'>哨兵全部正常</Badge>
                : <Badge variant='destructive'>{(data.audit.sentinel_alerts || []).length} 项哨兵告警</Badge>}
            </div>
            <span className='text-xs text-muted-foreground'>
              近 24h 回复 {data.audit.reply_count_24h ?? 0} 次 · 平均 {((Number(data.audit.avg_ms_24h) || 0) / 1000).toFixed(1)}s · 工具报错 {data.audit.tool_failed_24h ?? 0} · 慢对话 {(data.audit.slow_traces || []).length}
            </span>
          </CardHeader>
          <CardContent className='space-y-3 text-xs'>
            {(data.audit.sentinel_alerts || []).length > 0 && (
              <div className='space-y-1.5'>
                {(data.audit.sentinel_alerts || []).map((al: any) => (
                  <div key={al.key} className='flex flex-wrap items-center justify-between gap-2 rounded-lg border border-amber-500/40 bg-amber-500/5 px-3 py-1.5'>
                    <span className='text-amber-800 dark:text-amber-300'>{al.msg}</span>
                    <span className='font-mono text-[11px] text-muted-foreground'>{al.key}{al.ts_text ? ` · ${al.ts_text}` : ''}</span>
                  </div>
                ))}
              </div>
            )}
            {(data.audit.slow_traces || []).length > 0 && (
              <div className='space-y-1'>
                <div className='font-medium text-muted-foreground'>近 24h 慢对话（≥25s）</div>
                {(data.audit.slow_traces || []).slice(0, 3).map((st: any, idx: number) => (
                  <div key={idx} className='flex items-center justify-between gap-2 rounded border px-2.5 py-1'>
                    <span className='truncate'>{st.at_text} · {st.sender || '—'}：{st.prompt}</span>
                    <span className='shrink-0 font-mono text-amber-600 dark:text-amber-400'>{((Number(st.duration_ms) || 0) / 1000).toFixed(1)}s</span>
                  </div>
                ))}
              </div>
            )}
            {data.audit.audit_markdown && (
              <details className='rounded-lg border bg-muted/20 p-2.5'>
                <summary className='cursor-pointer font-medium'>
                  查看最新每日自查简报（{data.audit.audit_updated_text || 'latest'}）
                </summary>
                <pre className='mt-2 max-h-64 overflow-auto whitespace-pre-wrap font-mono text-[11px] leading-relaxed text-muted-foreground'>
                  {data.audit.audit_markdown}
                </pre>
              </details>
            )}
          </CardContent>
        </Card>
      )}
      <div className='grid gap-4 sm:grid-cols-2 lg:grid-cols-4'>
        {[
          { k: `CPU 负载 (${cores} 核)`, v: load1.toFixed(2), pct: Math.max(4, cpuPct), s: `5m ${host?.load?.['5m'] ?? '—'} · 15m ${host?.load?.['15m'] ?? '—'}` },
          { k: '内存占用', v: `${memPct.toFixed(1)}%`, pct: memPct, s: `${host?.mem?.used_human || '—'} / ${host?.mem?.total_human || '—'}` },
          { k: '根分区磁盘', v: diskPct ? `${diskPct.toFixed(1)}%` : '—', pct: diskPct, s: diskSub },
        ].map((it) => (
          <Card key={it.k}>
            <CardHeader className='flex flex-row items-center justify-between pb-2'><CardTitle className='text-sm font-medium text-muted-foreground'>{it.k}</CardTitle><span className='font-mono text-sm font-bold'>{it.v}</span></CardHeader>
            <CardContent>
              <div className='h-2 w-full overflow-hidden rounded-full bg-muted'><div className='h-full rounded-full bg-primary' style={{ width: `${it.pct}%` }} /></div>
              <p className='mt-2 text-xs text-muted-foreground'>{it.s}</p>
            </CardContent>
          </Card>
        ))}
        <Card>
          <CardHeader className='pb-2'><CardTitle className='text-sm font-medium text-muted-foreground'>持续运行时长</CardTitle></CardHeader>
          <CardContent><div className='text-lg font-bold'>{host.uptime_text || '—'}</div><p className='mt-1 font-mono text-xs text-muted-foreground'>{host.hostname || ''}</p></CardContent>
        </Card>
      </div>

      {!containers.length && <Card><CardContent className='py-4'><Empty>未获取到容器列表（可能为缓存未就绪或接口失败，点刷新全部重试）</Empty></CardContent></Card>}
      {containers.length > 0 && (
        <div className='grid gap-3 sm:grid-cols-2 lg:grid-cols-5'>
          {containers.map((c: any) => (
            <Card key={c.name}>
              <CardContent className='pt-4 pb-3 space-y-1.5'>
                <div className='flex items-center justify-between gap-2'>
                  <span className='truncate font-mono text-xs font-semibold'>{c.name}</span>
                  <Badge variant={!c.running || c.health === 'unhealthy' ? 'destructive' : c.health === 'starting' ? 'secondary' : 'default'} className='shrink-0 text-[10px]'>{!c.running ? (c.state || '停止') : c.health === 'healthy' ? '健康' : c.health === 'unhealthy' ? '不健康' : c.health === 'starting' ? '启动中' : '运行中·无健康检查'}</Badge>
                </div>
                <div className='text-[11px] text-muted-foreground truncate'>{c.status || '—'}</div>
                {(c.cpu_percent || c.mem_percent) && (
                <div className='flex items-center justify-between font-mono text-[11px] text-muted-foreground pt-1 border-t'>
                  <span>CPU {c.cpu_percent || '—'}</span>
                  <span>MEM {c.mem_percent || '—'}</span>
                </div>
                )}
              </CardContent>
            </Card>
          ))}
        </div>
      )}

      <div className='grid gap-4 lg:grid-cols-2'>
        <Card>
          <CardHeader className='flex flex-row items-center justify-between gap-2'>
            <CardTitle className='text-base'>错误记录 ({filteredErrs.length})</CardTitle>
            <div className='inline-flex rounded-lg border bg-muted/40 p-0.5 text-xs'>
              {([['all', '全部'], ['err', '仅报错'], ['slow', '慢接口']] as const).map(([k, label]) => (
                <button key={k} type='button' onClick={() => setErrFilter(k)}
                  className={`rounded-md px-2 py-0.5 transition-colors ${errFilter === k ? 'bg-background font-medium shadow-xs' : 'text-muted-foreground hover:text-foreground'}`}>
                  {label}
                </button>
              ))}
            </div>
          </CardHeader>
          <CardContent className='max-h-72 divide-y overflow-y-auto'>
            {filteredErrs.map((e: any, i: number) => (
              <div key={i} className='py-2.5'>
                <div className='flex items-center gap-2'>
                  <Badge variant={e.component === 'slow' ? 'secondary' : 'destructive'}>{e.component || 'err'}</Badge>
                  <span className='font-mono text-xs text-muted-foreground'>{fmtTime(e.at)}</span>
                </div>
                <p className='mt-1 text-xs text-muted-foreground'>{e.error}</p>
              </div>
            ))}
            {!filteredErrs.length && <Empty>当前筛选下零异常</Empty>}
          </CardContent>
        </Card>
        <Card>
          <CardHeader><CardTitle className='text-base'>数据备份 ({baks.length})</CardTitle></CardHeader>
          <CardContent className='max-h-72 divide-y overflow-y-auto'>
            {[...baks].sort((a: any, b: any) => (b.mtime || 0) - (a.mtime || 0)).map((b: any, i: number) => {
              const ageDays = b.age_seconds != null ? Math.floor(b.age_seconds / 86400) : null
              const usable = Number(b.size || 0) > 1024
              return (
              <div key={i} className='flex items-center justify-between gap-2 py-2.5 text-sm'>
                <span className='min-w-0'>
                  <span className='block truncate font-mono text-xs'>{b.file || b.name || b}</span>
                  <span className='text-[11px] text-muted-foreground'>{i === 0 ? '最新一份' : '旧备份'}{ageDays != null ? ` · ${ageDays} 天前` : ''}</span>
                </span>
                <span className='flex shrink-0 items-center gap-1.5 text-xs text-muted-foreground'>
                  {b.size_human || b.size || ''}
                  <Badge variant={usable ? 'secondary' : 'destructive'} className='text-[10px]'>{usable ? '可用' : '疑似损坏'}</Badge>
                  {ageDays != null && ageDays > 7 && <Badge variant='outline' className='border-amber-500/50 text-[10px] text-amber-600'>太旧</Badge>}
                </span>
              </div>
              )
            })}
            {!baks.length && <Empty>暂无备份</Empty>}
          </CardContent>
        </Card>
      </div>
      <Card>
        <CardHeader className='flex flex-wrap flex-row items-center justify-between gap-2'>
          <div>
            <CardTitle className='text-base'>实时运行日志 ({logContainer})</CardTitle>
            <CardDescription>最近 {logs.length} 条容器标准输出</CardDescription>
          </div>
          <div className='flex flex-wrap items-center gap-2'>
            <Input value={logGrep} onChange={(e) => setLogGrep(e.target.value)}
              onKeyDown={(e) => { if (e.key === 'Enter') refreshLogs() }}
              placeholder='过滤日志…' className='h-8 w-full min-w-0 text-xs sm:w-44' />
            {logGrep && <Button variant='ghost' size='sm' onClick={() => setLogGrep('')}>清除</Button>}
            <Button variant='outline' size='sm' onClick={async () => { const txt = logs.map((l: any) => typeof l === 'string' ? l : (l.text || l.message || '')).join('\n'); if (await copyText(txt)) toast.success('日志已复制'); else toast.error('复制失败') }}>复制日志</Button>
            <Button variant='outline' size='sm' disabled={logLoading} onClick={refreshLogs}>
              <RefreshCw className={`mr-1.5 size-3.5 ${logLoading ? 'animate-spin' : ''}`} />刷新日志
            </Button>
          </div>
        </CardHeader>
        <CardContent>
          <pre className='max-h-96 overflow-auto whitespace-pre-wrap break-all rounded-lg border bg-muted/30 p-3 font-mono text-xs leading-relaxed'>
            {logs.map((l: any) => typeof l === 'string' ? l : (l.text || `[${fmtTime(l.at || l.ts)}] ${l.level || ''} ${l.message || l.msg || ''}`)).join('\n') || '暂无日志'}
          </pre>
        </CardContent>
      </Card>
    </div>
  )
}

/* ── 16. 安全与定时 ── */
export function SecurityPage() {
  const [tokens, setTokens] = useState<any[]>([])
  const [jobs, setJobs] = useState<any[]>([])
  const [timers, setTimers] = useState<any[]>([])
  const [sessions, setSessions] = useState<any[]>([])
  const [newName, setNewName] = useState('')
  const [newDays, setNewDays] = useState('30')
  const [createdToken, setCreatedToken] = useState<string | null>(null)
  const [creating, setCreating] = useState(false)

  const [partErr, setPartErr] = useState<Record<string, string>>({})
  const load = useCallback(async () => {
    const errs: Record<string, string> = {}
    const [s, t, j] = await Promise.all([
      fmGet('/api/v2/sessions').catch((e: any) => { errs.sessions = e.message; return { items: [] } }),
      fmGet('/api/v2/tokens').catch((e: any) => { errs.tokens = e.message; return { items: [] } }),
      fmGet('/api/v2/scheduled').catch((e: any) => { errs.jobs = e.message; return { items: [] } }),
    ])
    setPartErr(errs)
    setSessions(s.items || s.sessions || [])
    setTokens(t.items || t.tokens || [])
    setJobs(j.rows || j.items || j.jobs || [])
    setTimers(j.system_timers || [])
  }, [])
  useEffect(() => { load() }, [load])

  const createToken = async () => {
    const name = newName.trim()
    if (!name) { toast.error('请输入令牌名称'); return }
    const days = Math.max(1, Math.min(365, Number(newDays) || 30))
    const expires_at = Math.floor(Date.now() / 1000) + days * 86400
    setCreating(true)
    try {
      const res = await fmPost('/api/auth/tokens', { name, expires_at })
      const val = typeof res?.token === 'string' ? res.token : (res?.token?.token || res?.token?.value || res?.value || '')
      setCreatedToken(val ? String(val) : null)
      if (!val) toast.warning('令牌已创建但接口未返回明文，请到列表确认')
      setNewName('')
      toast.success('访问令牌创建成功')
      load()
    } catch (e: any) { toast.error('创建失败：' + e.message) }
    finally { setCreating(false) }
  }

  const isTokenActive = (t: any) => t.enabled !== false && !t.revoked_at && !t.expired
  const activeTokens = tokens.filter(isTokenActive)
  const activeCount = activeTokens.length

  const fmtRemain = (sec: any) => {
    const n = Number(sec || 0)
    if (!n || n <= 0) return '即将过期'
    if (n >= 86400) return `剩余 ${Math.floor(n / 86400)} 天`
    if (n >= 3600) return `剩余 ${Math.floor(n / 3600)} 小时`
    return `剩余 ${Math.max(1, Math.floor(n / 60))} 分钟`
  }

  return (
    <div className='space-y-6'>
      <PageHeader title='安全与定时任务' desc={`在线会话 ${sessions.length} 个 · 有效令牌 ${activeCount} 个 · 计划任务 ${jobs.length} 个`} />

      <Card>
        <CardHeader className='flex flex-row items-center justify-between gap-2 pb-3'>
          <div>
            <CardTitle className='text-base'>在线登录会话 ({sessions.length})</CardTitle>
            <CardDescription>30 天免登录持久化会话列表，支持踢出异常会话</CardDescription>
          </div>
        </CardHeader>
        <CardContent className='divide-y'>
          {[...sessions].sort((a: any, b: any) => Number(b.current || 0) - Number(a.current || 0)).map((s: any, i: number) => (
            <div key={s.session_id || i} className='flex flex-wrap items-center justify-between gap-3 py-2.5'>
              <div className='min-w-0'>
                <div className='flex items-center gap-2'>
                  <span className='text-sm font-medium'>{s.username || 'admin'}</span>
                  <Badge variant={s.is_admin ? 'default' : 'secondary'}>{s.is_admin ? '管理员' : '只读'}</Badge>
                  {s.current && <Badge>当前会话 · 置顶</Badge>}
                </div>
                <div className='mt-0.5 font-mono text-xs text-muted-foreground'>
                  ID {s.session_id} · 登录于 {s.login_at_text || '—'} · {fmtRemain(s.remaining_seconds)}
                </div>
              </div>
              {!s.current && (
                <Button variant='destructive' size='sm' onClick={async () => {
                  if (!(await confirmAsk('踢出该登录会话？', `${s.username || 'admin'} (${s.session_id}) 将需要重新登录。`, true))) return
                  try { await fmDelete('/api/v2/sessions/' + encodeURIComponent(s.session_id)); toast.success('已踢出会话'); load() }
                  catch (e: any) { toast.error('操作失败：' + e.message) }
                }}>踢下线</Button>
              )}
            </div>
          ))}
          {!sessions.length && <Empty>{partErr.sessions ? `无权限或加载失败：${partErr.sessions}（只读账号不能查看会话）` : '暂无在线会话'}</Empty>}
        </CardContent>
      </Card>

      <div className='grid gap-4 lg:grid-cols-2'>
        <Card>
          <CardHeader className='space-y-3'>
            <div className='flex flex-wrap items-center justify-between gap-2'>
              <CardTitle className='text-base'>访问令牌 ({activeTokens.length})</CardTitle>
              <span className='text-xs text-muted-foreground'>已吊销或过期令牌已自动隐藏</span>
            </div>
            <div className='flex flex-wrap items-center gap-2'>
              <Input value={newName} onChange={(e) => setNewName(e.target.value)} placeholder='只读令牌名称…' className='h-8 flex-1 min-w-0 text-xs sm:min-w-[140px]' />
              <Input value={newDays} onChange={(e) => setNewDays(e.target.value)} type='number' min={1} max={365} className='h-8 w-20 text-xs font-mono' title='有效天数' />
              <span className='text-xs text-muted-foreground'>天</span>
              <Button size='sm' disabled={creating} onClick={createToken}>新建令牌</Button>
            </div>
            {createdToken && (
              <div className='flex items-center justify-between gap-2 rounded-lg border border-emerald-500/40 bg-emerald-500/5 px-3 py-2 text-xs'>
                <span className='truncate font-mono'>{createdToken}</span>
                <div className='flex shrink-0 items-center gap-1.5'>
                  <Button size='sm' variant='outline' className='h-7 text-xs' onClick={async () => { if (await copyText(createdToken)) toast.success('已复制密钥'); else toast.error('复制失败，请手动选中') }}>复制</Button>
                  <Button size='sm' variant='ghost' className='h-7 text-xs' onClick={() => setCreatedToken(null)}>关闭</Button>
                </div>
              </div>
            )}
          </CardHeader>
          <CardContent className='max-h-96 divide-y overflow-y-auto'>
            {activeTokens.map((t) => (
              <div key={t.id} className='flex items-center justify-between gap-3 py-2.5'>
                <div className='min-w-0'>
                  <div className='truncate text-sm font-medium'>{t.name || t.id}</div>
                  <div className='font-mono text-xs text-muted-foreground'>
                    {t.value || t.prefix || t.id}{t.expires_at_text ? ` · 到期 ${t.expires_at_text.slice(0, 10)}` : ''}
                    {t.last_used_text ? ` · 最后使用 ${t.last_used_text}` : ' · 从未使用'}
                  </div>
                  {(!t.last_used_at || Date.now() / 1000 - t.last_used_at > 30 * 86400) && (
                    <div className='mt-0.5 text-[11px] text-amber-600'>久未使用，建议吊销</div>
                  )}
                </div>
                <div className='flex shrink-0 items-center gap-2'>
                  <Badge variant='default'>有效</Badge>
                  <Button variant='destructive' size='sm' onClick={async () => { if (await confirmAsk('吊销该令牌？', t.name || t.id, true)) { await fmPost('/api/v2/tokens/revoke', { id: t.id }); toast.success('已吊销'); load() } }}>吊销</Button>
                </div>
              </div>
            ))}
            {!activeTokens.length && <Empty>{partErr.tokens ? `无权限或加载失败：${partErr.tokens}（只读账号不能查看令牌）` : '暂无有效令牌，可点击上方「新建令牌」创建'}</Empty>}
          </CardContent>
        </Card>
        <Card>
          <CardHeader>
            <CardTitle className='text-base'>计划任务 ({jobs.length})</CardTitle>
            <CardDescription>系统定时器 + 群定时消息待发数（管理入口在 FM 行为页）</CardDescription>
          </CardHeader>
          <CardContent className='max-h-96 divide-y overflow-y-auto'>
            {timers.map((j: any, i: number) => (
              <div key={'timer' + i} className='flex items-center justify-between gap-3 py-2.5'>
                <div className='min-w-0'>
                  <div className='truncate text-sm font-medium'>{j.name}</div>
                  <div className='mt-0.5 text-xs text-muted-foreground'>{j.note}</div>
                </div>
                <Badge variant='secondary' className='shrink-0'>{j.cron}</Badge>
              </div>
            ))}
            <div className='flex flex-wrap items-center justify-between gap-3 py-2.5'>
              <div className='min-w-0 text-sm'>群定时消息 <span className='font-mono font-semibold'>{jobs.length}</span> 条待发
                <span className='block text-xs text-muted-foreground'>新建与取消统一在 FM 行为页管理，此处不再重复操作</span>
              </div>
              <Button variant='outline' size='sm' onClick={() => go('behavior')}>去 FM 行为页管理 →</Button>
            </div>
            {!jobs.length && !timers.length && <Empty>{partErr.jobs ? `加载失败：${partErr.jobs}` : '暂无计划任务'}</Empty>}
          </CardContent>
        </Card>
      </div>
    </div>
  )
}

/* ── 17. 代理节点 ── */
type DualDelay = { gemini?: number | null; codex?: number | null }

export function ProxyPage() {
  const [st, setSt] = useState<any>(null)
  const [subUrl, setSubUrl] = useState('')
  const [subUpdatedAt, setSubUpdatedAt] = useState('')
  const [updatingSub, setUpdatingSub] = useState(false)
  const [delays, setDelays] = useState<Record<string, DualDelay>>({})
  const [testingDelay, setTestingDelay] = useState(false)
  const [testingTarget, setTestingTarget] = useState('')
  const [switchingKey, setSwitchingKey] = useState('')
  const [query, setQuery] = useState('')
  const [hideHk, setHideHk] = useState(true)
  const [onlyAlive, setOnlyAlive] = useState(false)
  const [sortBy, setSortBy] = useState<'default' | 'gemini' | 'codex'>('default')
  const [probeRes, setProbeRes] = useState<{ gemini?: any; codex?: any }>({})

  const load = useCallback(async () => {
    try {
      const [res, sub] = await Promise.all([
        fmGet('/api/v2/proxy/status'),
        fmGet('/api/v2/proxy/subscription').catch(() => null),
      ])
      setSt(res)
      if (sub) {
        if (sub.url) setSubUrl(String(sub.url))
        setSubMasked(!!sub.masked || String(sub.url || '').includes('***'))
        setSubUpdatedAt(String(sub.updated_at || ''))
      }
    } catch (e: any) {
      toast.error('读取代理状态失败：' + e.message)
    }
  }, [])

  useEffect(() => { load() }, [load])

  const [subMasked, setSubMasked] = useState(false)
  const updateSubscription = async () => {
    if (!subUrl.trim()) {
      if (!(await confirmAsk('订阅链接为空', '将以空订阅更新，可能清空现有节点。确定继续？', true))) return
    } else if (!/^https?:\/\//.test(subUrl.trim())) return toast.error('订阅链接须以 http:// 或 https:// 开头')
    if (subMasked && subUrl.includes('***')) return toast.error('当前是脱敏订阅，只读账号不能更新；请粘贴完整链接')
    setUpdatingSub(true)
    try {
      const res = await fmPost('/api/v2/proxy/subscription/update', { url: subUrl.trim() }, 35000)
      setSt(res)
      if (res?.sub?.url) setSubUrl(String(res.sub.url))
      if (res?.sub?.updated_at) setSubUpdatedAt(String(res.sub.updated_at))
      setDelays({})
      toast.success(`订阅更新成功，共加载 ${res?.count ?? (res?.nodes || []).length} 个节点`)
    } catch (e: any) { toast.error('更新订阅失败：' + e.message) }
    finally { setUpdatingSub(false) }
  }

  const testDelay = async (name = '', mode: 'both' | 'gemini' | 'codex' = 'both') => {
    setTestingDelay(true)
    try {
      const res = await fmPost('/api/v2/proxy/delay', { name, mode }, 40000)
      const incoming = res?.delays || {}
      setDelays((prev) => {
        const next: Record<string, DualDelay> = { ...prev }
        for (const [k, v] of Object.entries(incoming)) {
          if (typeof v === 'object' && v !== null) {
            const vd = v as DualDelay
            next[k] = {
              gemini: mode === 'codex' ? prev[k]?.gemini : (vd.gemini ?? null),
              codex: mode === 'gemini' ? prev[k]?.codex : (vd.codex ?? null),
            }
          } else {
            next[k] = { gemini: (v as number | null) ?? null, codex: prev[k]?.codex }
          }
        }
        return next
      })
      toast.success(name ? `测速完成：${name}` : '全节点双协议测速完成')
    } catch (e: any) { toast.error('测速失败：' + e.message) }
    finally { setTestingDelay(false) }
  }

  const verifyTarget = async (target: 'gemini' | 'codex' | 'all') => {
    setTestingTarget(target)
    try {
      const res = await fmPost('/api/v2/proxy/test', { target }, 32000)
      setProbeRes((prev) => ({
        gemini: res?.gemini ?? prev.gemini,
        codex: res?.codex ?? prev.codex,
      }))
      const items = [
        res?.gemini ? `Gemini: ${res.gemini.ok ? '可用' : '异常'}` : '',
        res?.codex ? `Codex: ${res.codex.ok ? '可用' : '异常'}` : '',
      ].filter(Boolean)
      const allOk = (!res?.gemini || res.gemini.ok) && (!res?.codex || res.codex.ok)
      if (allOk) toast.success(items.join(' · ') || '实测连通正常')
      else toast.warning(items.join(' · ') || '部分通道实测异常')
    } catch (e: any) { toast.error('真机测试失败：' + e.message) }
    finally { setTestingTarget('') }
  }

  const selectNode = async (name: string, group: 'gemini' | 'codex') => {
    const key = `${group}:${name}`
    setSwitchingKey(key)
    try {
      const res = await fmPost('/api/v2/proxy/select', { name, group })
      setSt(res)
      toast.success(`${group === 'codex' ? 'Codex (7891)' : 'Gemini (7890)'} 已切换至：${name}`)
    } catch (e: any) { toast.error('切换失败：' + e.message) }
    finally { setSwitchingKey('') }
  }

  const allNodes: any[] = st?.nodes || []
  const geminiNodes: any[] = st?.gemini_nodes || allNodes.filter((n: any) => n.is_japan)
  const geminiNow = String(st?.gemini_now || st?.manual_now || '')
  const codexNow = String(st?.codex_now || '')

  const visibleNodes = useMemo(() => {
    const q = query.trim().toLowerCase()
    const list = allNodes.filter((n) => {
      const name = String(n.name || '')
      if (q && !name.toLowerCase().includes(q) && !String(n.type || '').toLowerCase().includes(q)) return false
      if (hideHk && (n.codex_warn || n.is_hk || /香港|香江|澳门|🇭🇰|🇲🇴/.test(name))) return false
      if (onlyAlive) {
        const d = delays[name]
        const okG = typeof d?.gemini === 'number' && d.gemini > 0
        const okC = typeof d?.codex === 'number' && d.codex > 0
        if (!okG && !okC) return false
      }
      return true
    })
    if (sortBy === 'default') return list
    return [...list].sort((a, b) => {
      const da = delays[a.name]?.[sortBy]
      const db = delays[b.name]?.[sortBy]
      const va = typeof da === 'number' && da > 0 ? da : 999999
      const vb = typeof db === 'number' && db > 0 ? db : 999999
      return va - vb
    })
  }, [allNodes, query, hideHk, onlyAlive, sortBy, delays])

  const renderMs = (val: number | null | undefined, tested: boolean, warnText = '') => {
    if (!tested) return <span className='text-muted-foreground text-xs'>—</span>
    if (typeof val === 'number' && val > 0) {
      return (
        <span className={cn('font-mono text-xs font-semibold', val < 550 ? 'text-emerald-600 dark:text-emerald-400' : 'text-amber-600 dark:text-amber-400')}>
          {val} ms{warnText ? <span className='ml-1 font-normal text-amber-600'>{warnText}</span> : null}
        </span>
      )
    }
    return <span className='text-destructive font-mono text-xs font-semibold'>超时/不可用</span>
  }

  return (
    <div className='space-y-5'>
      <PageHeader title='代理节点' desc='独立控制 Gemini (7890) 与 Codex (7891) 出口节点，支持双协议测速与真机可用性校验'
        actions={
          <div className='flex flex-wrap items-center gap-2'>
            <Button variant='outline' size='sm' disabled={testingDelay} onClick={() => testDelay('', 'both')}>
              <Zap className={`mr-1.5 size-3.5 ${testingDelay ? 'animate-pulse' : ''}`} />{testingDelay ? '测速中…' : '全节点双测速'}
            </Button>
            <Button size='sm' disabled={!!testingTarget} onClick={() => verifyTarget('all')}>
              <ShieldCheck className={`mr-1.5 size-3.5 ${testingTarget === 'all' ? 'animate-pulse' : ''}`} />{testingTarget === 'all' ? '实测中…' : '一键实测双通道'}
            </Button>
          </div>
        } />

      <div className='grid gap-4 sm:grid-cols-2'>
        <Card className='border-primary/40'>
          <CardHeader className='flex flex-row flex-wrap items-center justify-between gap-2 space-y-0 pb-2'>
            <CardTitle className='text-sm font-medium text-muted-foreground'>Gemini / 主力出口（7890）</CardTitle>
            <div className='flex items-center gap-1.5'>
              {geminiNow !== '🇯🇵 Gemini 自动优选' && geminiNow !== '🚀 自动选择' && (
                <Button variant='ghost' size='sm' className='h-7 px-2 text-xs' disabled={!!switchingKey} onClick={() => selectNode('🇯🇵 Gemini 自动优选', 'gemini')}>切回自动</Button>
              )}
              <Button variant='outline' size='sm' className='h-7 px-2.5 text-xs' disabled={!!testingTarget} onClick={() => verifyTarget('gemini')}>
                <ShieldCheck className='mr-1 size-3' />{testingTarget === 'gemini' ? '测试中…' : '测试 Gemini'}
              </Button>
            </div>
          </CardHeader>
          <CardContent className='space-y-2'>
            <div className='flex flex-wrap items-center gap-2'>
              <Globe className='size-4 text-primary shrink-0' />
              <span className='truncate text-sm font-semibold'>{geminiNow || '—'}</span>
              {st?.gemini_effective && st.gemini_effective !== geminiNow && (
                <Badge variant='secondary' className='text-[11px]'>当前落点：{st.gemini_effective}</Badge>
              )}
            </div>
            <p className='text-xs text-muted-foreground'>agy (Gemini) 出口 · 只准用日本节点（谷歌订阅为日本地区），自动优选也只在日本节点内选</p>
            {probeRes.gemini && (
              <div className={cn('rounded-md border px-2.5 py-2 text-xs', probeRes.gemini.ok ? 'border-emerald-500/40 bg-emerald-500/10 text-emerald-700 dark:text-emerald-300' : 'border-destructive/40 bg-destructive/10 text-destructive')}>
                <div className='flex items-center justify-between font-medium'>
                  <span>{probeRes.gemini.ok ? '✅ Gemini 实测正常可用' : '❌ Gemini 实测异常'}</span>
                  {probeRes.gemini.latency_ms ? <span className='font-mono'>{probeRes.gemini.latency_ms} ms</span> : null}
                </div>
                <p className='mt-0.5 opacity-90'>{probeRes.gemini.detail}</p>
              </div>
            )}
          </CardContent>
        </Card>

        <Card className='border-emerald-500/40'>
          <CardHeader className='flex flex-row flex-wrap items-center justify-between gap-2 space-y-0 pb-2'>
            <CardTitle className='text-sm font-medium text-muted-foreground'>Codex / OpenAI 专用出口（7891）</CardTitle>
            <div className='flex items-center gap-1.5'>
              {codexNow !== '⚡ Codex 自动优选' && (
                <Button variant='ghost' size='sm' className='h-7 px-2 text-xs' disabled={!!switchingKey} onClick={() => selectNode('⚡ Codex 自动优选', 'codex')}>切回自动</Button>
              )}
              <Button variant='outline' size='sm' className='h-7 px-2.5 text-xs' disabled={!!testingTarget} onClick={() => verifyTarget('codex')}>
                <ShieldCheck className='mr-1 size-3' />{testingTarget === 'codex' ? '测试中…' : '测试 Codex'}
              </Button>
            </div>
          </CardHeader>
          <CardContent className='space-y-2'>
            <div className='flex flex-wrap items-center gap-2'>
              <Zap className='size-4 text-emerald-500 shrink-0' />
              <span className='truncate text-sm font-semibold'>{codexNow || '—'}</span>
              {st?.codex_effective && st.codex_effective !== codexNow && (
                <Badge variant='secondary' className='text-[11px]'>当前落点：{st.codex_effective}</Badge>
              )}
            </div>
            <p className='text-xs text-muted-foreground'>独立策略组：AI/Google 出口固定日本节点，Codex 单独走此节点</p>
            {probeRes.codex && (
              <div className={cn('rounded-md border px-2.5 py-2 text-xs', probeRes.codex.ok ? 'border-emerald-500/40 bg-emerald-500/10 text-emerald-700 dark:text-emerald-300' : 'border-destructive/40 bg-destructive/10 text-destructive')}>
                <div className='flex items-center justify-between font-medium'>
                  <span>{probeRes.codex.ok ? '✅ Codex 实测正常可用' : '❌ Codex 实测受限/异常'}</span>
                  {probeRes.codex.latency_ms ? <span className='font-mono'>{probeRes.codex.latency_ms} ms</span> : null}
                </div>
                <p className='mt-0.5 opacity-90'>{probeRes.codex.detail}</p>
              </div>
            )}
          </CardContent>
        </Card>
      </div>

      <Card className='border-primary/40'>
        <CardHeader className='flex flex-row flex-wrap items-center justify-between gap-2 space-y-0 pb-2'>
          <CardTitle className='text-sm font-medium'>🇯🇵 Gemini 节点（仅日本）</CardTitle>
          <span className='text-xs text-muted-foreground'>共 {geminiNodes.length} 个 · 非日本节点不能设为 Gemini</span>
        </CardHeader>
        <CardContent className='space-y-1.5'>
          {geminiNodes.map((n: any) => {
            const name = String(n.name || '')
            const gAct = name === geminiNow || (!!n.gemini_active && geminiNow === name)
            const d = delays[name]
            const hasTested = Object.prototype.hasOwnProperty.call(delays, name)
            return (
              <div key={name} className={cn('flex flex-wrap items-center justify-between gap-2 rounded-lg px-3 py-2', gAct ? 'bg-primary/[0.06]' : 'bg-muted/30')}>
                <div className='flex flex-wrap items-center gap-1.5 min-w-0'>
                  <span className='text-sm font-medium'>{name}</span>
                  <Badge variant='outline' className='font-mono text-[10px] px-1.5 py-0'>{n.type || 'proxy'}</Badge>
                  {gAct && <Badge className='text-[10px] px-1.5 py-0'>Gemini 在用</Badge>}
                  {hasTested && renderMs(d?.gemini, true)}
                </div>
                <div className='flex items-center gap-1.5'>
                  <Button variant='ghost' size='sm' className='h-7 px-2 text-xs' disabled={testingDelay} onClick={() => testDelay(name, 'gemini')}>测速</Button>
                  <Button size='sm' variant={gAct ? 'secondary' : 'outline'} className='h-7 px-2.5 text-xs'
                    disabled={gAct || switchingKey === `gemini:${name}`} onClick={() => selectNode(name, 'gemini')}>
                    {gAct ? 'Gemini ✓' : switchingKey === `gemini:${name}` ? '切换中…' : '设为 Gemini'}
                  </Button>
                </div>
              </div>
            )
          })}
          {!geminiNodes.length && <p className='py-4 text-center text-xs text-muted-foreground'>暂无日本节点</p>}
        </CardContent>
      </Card>

      <Card>
        <CardContent className='space-y-2.5 pt-4 pb-4'>
          <div className='flex flex-wrap items-center gap-2'>
            <span className='text-xs font-medium text-muted-foreground shrink-0'>订阅链接：</span>
            <Input value={subUrl} onChange={(e) => { setSubUrl(e.target.value); setSubMasked(false) }}
              placeholder={subMasked ? '粘贴完整链接可更新' : '粘贴订阅链接…'} className='h-8 flex-1 min-w-0 text-xs font-mono sm:min-w-[260px]' />
            {subMasked && <Badge variant='secondary'>只读脱敏</Badge>}
            <Button size='sm' variant='outline' className='h-8 text-xs' disabled={updatingSub} onClick={updateSubscription}>
              <RefreshCw className={`mr-1.5 size-3.5 ${updatingSub ? 'animate-spin' : ''}`} />{updatingSub ? '更新中…' : '更新订阅'}
            </Button>
          </div>
          {((st?.meta_info || []).length > 0 || subUpdatedAt) && (
            <div className='flex flex-wrap items-center justify-between gap-2 text-xs'>
              <div className='flex flex-wrap items-center gap-2'>
                {(st?.meta_info || []).map((info: string) => (
                  <Badge key={info} variant='secondary' className='font-mono text-[11px]'>{info}</Badge>
                ))}
              </div>
              {subUpdatedAt && <span className='text-[11px] text-muted-foreground font-mono shrink-0'>配置更新于 {subUpdatedAt}</span>}
            </div>
          )}
        </CardContent>
      </Card>

      <div className='flex flex-wrap items-center justify-between gap-2.5'>
        <div className='flex flex-wrap items-center gap-2'>
          <div className='relative w-full min-w-0 sm:w-56'>
            <Search className='pointer-events-none absolute left-2.5 top-2 size-3.5 text-muted-foreground' />
            <Input value={query} onChange={(e) => setQuery(e.target.value)} onKeyDown={(e) => { if (e.key === 'Escape') setQuery('') }} placeholder='搜节点 / 地区…' className='h-8 pl-8 text-xs' />
          </div>
          <Button size='sm' variant={hideHk ? 'default' : 'outline'} className='h-8 text-xs' onClick={() => setHideHk((v) => !v)}>
            {hideHk ? '已隐藏港/澳节点' : '隐藏港/澳节点'}
          </Button>
          <Button size='sm' variant={onlyAlive ? 'default' : 'outline'} className='h-8 text-xs' onClick={() => setOnlyAlive((v) => !v)}>
            仅看测通节点
          </Button>
        </div>
        <div className='inline-flex items-center rounded-lg border bg-muted/40 p-0.5 text-xs'>
          <button type='button' onClick={() => setSortBy('default')} className={cn('rounded-md px-2.5 py-1', sortBy === 'default' ? 'bg-background font-medium shadow-xs' : 'text-muted-foreground')}>默认</button>
          <button type='button' onClick={() => setSortBy('gemini')} className={cn('rounded-md px-2.5 py-1', sortBy === 'gemini' ? 'bg-background font-medium shadow-xs' : 'text-muted-foreground')}>按 Gemini 延迟</button>
          <button type='button' onClick={() => setSortBy('codex')} className={cn('rounded-md px-2.5 py-1', sortBy === 'codex' ? 'bg-background font-medium shadow-xs' : 'text-muted-foreground')}>按 Codex 延迟</button>
        </div>
      </div>

      <Card>
        <div className='max-w-full overflow-x-auto [-webkit-overflow-scrolling:touch]'>
          <table className='w-full text-sm sm:min-w-[680px]'>
            <thead>
              <tr className='border-b bg-muted/30 text-left text-xs text-muted-foreground'>
                <th className='px-3 py-2.5 font-medium sm:px-4'>节点 ({visibleNodes.length}/{allNodes.length})</th>
                <th className='px-2 py-2.5 font-medium whitespace-nowrap sm:px-3'>Gemini</th>
                <th className='hidden px-3 py-2.5 font-medium whitespace-nowrap sm:table-cell'>Codex 连通</th>
                <th className='px-3 py-2.5 text-right font-medium sm:px-4'>操作</th>
              </tr>
            </thead>
            <tbody className='divide-y'>
              {visibleNodes.map((n: any) => {
                const name = String(n.name || '')
                const isHk = !!n.is_hk || /香港|香江|澳门|🇭🇰|🇲🇴/.test(name)
                const gAct = !!n.gemini_active || name === geminiNow
                const cAct = !!n.codex_active || name === codexNow
                const d = delays[name]
                const hasTested = Object.prototype.hasOwnProperty.call(delays, name)
                return (
                  <tr key={name} className={cn('hover:bg-muted/30 transition-colors', (gAct || cAct) && 'bg-primary/[0.03]')}>
                    <td className='px-3 py-2.5 sm:px-4'>
                      <div className='flex flex-wrap items-center gap-1.5'>
                        <span className='font-medium'>{name}</span>
                        <Badge variant='outline' className='hidden font-mono text-[10px] px-1.5 py-0 sm:inline-flex'>{n.type || 'proxy'}</Badge>
                        {isHk ? <Badge variant='secondary' className='text-[10px] px-1.5 py-0 text-amber-600 dark:text-amber-400'>香港禁用</Badge> : n.codex_warn && <Badge variant='secondary' className='text-[10px] px-1.5 py-0 text-amber-600 dark:text-amber-400'>限Codex区</Badge>}
                        {gAct && <Badge className='text-[10px] px-1.5 py-0'>Gemini 在用</Badge>}
                        {cAct && <Badge className='bg-emerald-600 hover:bg-emerald-600 text-[10px] px-1.5 py-0'>Codex 在用</Badge>}
                      </div>
                    </td>
                    <td className='px-2 py-2.5 whitespace-nowrap sm:px-3'>{renderMs(d?.gemini, hasTested)}</td>
                    <td className='hidden px-3 py-2.5 whitespace-nowrap sm:table-cell'>{renderMs(d?.codex, hasTested, n.codex_warn ? '(易403)' : '')}</td>
                    <td className='px-3 py-2.5 sm:px-4'>
                      <div className='flex flex-nowrap items-center justify-end gap-1.5'>
                        <Button variant='ghost' size='sm' className='h-7 px-1.5 text-[11px] sm:px-2 sm:text-xs' disabled={testingDelay} onClick={() => testDelay(name, 'both')}>测速</Button>
                        <Button size='sm' variant={gAct ? 'secondary' : 'outline'} className='h-7 px-1.5 text-[11px] sm:px-2.5 sm:text-xs'
                          title={n.is_japan ? '设为 Gemini 出口' : 'Gemini 只准用日本节点'}
                          disabled={gAct || !n.is_japan || switchingKey === `gemini:${name}`} onClick={() => selectNode(name, 'gemini')}>
                          {gAct ? 'Gemini ✓' : !n.is_japan ? <><span className='sm:hidden'>仅日本</span><span className='hidden sm:inline'>Gemini 仅日本</span></> : switchingKey === `gemini:${name}` ? '切换中…' : <><span className='sm:hidden'>Gemini</span><span className='hidden sm:inline'>设为 Gemini</span></>}
                        </Button>
                        <Button size='sm' variant={cAct ? 'secondary' : 'default'} className={cn('h-7 px-1.5 text-[11px] sm:px-2.5 sm:text-xs', !cAct && !isHk && 'bg-emerald-600 hover:bg-emerald-700 text-white')}
                          title={isHk ? 'FM 禁用香港节点（谷歌订阅为日本地区）' : '设为 Codex 出口'}
                          disabled={cAct || isHk || switchingKey === `codex:${name}`} onClick={() => selectNode(name, 'codex')}>
                          {cAct ? 'Codex ✓' : isHk ? '香港禁用' : switchingKey === `codex:${name}` ? '切换中…' : <><span className='sm:hidden'>Codex</span><span className='hidden sm:inline'>设为 Codex</span></>}
                        </Button>
                      </div>
                    </td>
                  </tr>
                )
              })}
              {!visibleNodes.length && (
                <tr><td colSpan={4} className='py-10'><Empty>暂无匹配的代理节点</Empty></td></tr>
              )}
            </tbody>
          </table>
        </div>
      </Card>
    </div>
  )
}

/* ── 19. B站冲浪 ── */
export function BiliPage() {
  const [st, setSt] = useState<any>({
    public_ready: true,
    logged_in: false,
    status: 'public_only',
    nickname: '',
    level: 0,
    has_bili_jct: false,
    qr_data_url: '',
    message: '免登录公开冲浪就绪；扫码小号解锁 AI 字幕与发评/动态',
  })
  const [autoCfg, setAutoCfg] = useState<any>({
    enabled: true,
    interval_min: 60,
    count: 2,
    quiet_hours: true,
    watch_mode: 'hot',
    watch_keywords: '',
    auto_share_enabled: false,
    auto_share_group_id: '',
    auto_share_daily_limit: 2,
    auto_share_sent_today: 0,
    write_enabled: false,
    write_daily_limit: 6,
    write_cooldown_sec: 120,
    write_count_today: 0,
    auto_comment_enabled: false,
    auto_comment_daily_limit: 2,
    auto_comment_count_today: 0,
    auto_comment_last_error: '',
    is_quiet_now: false,
    running_auto: false,
    last_run_at: 0,
    next_run_at: 0,
    last_error: '',
  })
  const [records, setRecords] = useState<any[]>([])
  const [actions, setActions] = useState<any[]>([])
  const [stats, setStats] = useState<any>({ total: 0, today: 0, auto: 0, qq: 0, manual: 0 })
  const [srcFilter, setSrcFilter] = useState<'all' | 'auto' | 'qq' | 'manual'>('all')
  const [kwFilter, setKwFilter] = useState('')
  const [groups, setGroups] = useState<any[]>([])
  const [shareTarget, setShareTarget] = useState<any | null>(null)
  const [shareGid, setShareGid] = useState('')
  const [sharing, setSharing] = useState(false)

  const [showAuth, setShowAuth] = useState(false)
  const [authTab, setAuthTab] = useState<'qr' | 'cookie'>('qr')
  const [busy, setBusy] = useState(false)
  const [browsing, setBrowsing] = useState(false)
  const [browseKw, setBrowseKw] = useState('')
  const [watchKwInput, setWatchKwInput] = useState('')
  const [cookieText, setCookieText] = useState('')
  const [zoomSrc, setZoomSrc] = useState('')

  const [writeTab, setWriteTab] = useState<'comment' | 'dynamic'>('comment')
  const [cmtTarget, setCmtTarget] = useState('')
  const [cmtText, setCmtText] = useState('')
  const [dynText, setDynText] = useState('')
  const [writing, setWriting] = useState(false)
  const [profile, setProfile] = useState<any>(null)
  const [profileSummary, setProfileSummary] = useState('')
  const [profileKw, setProfileKw] = useState('')
  const [bangumi, setBangumi] = useState<any[]>([])
  const [bangumiKw, setBangumiKw] = useState('')
  const [bangumiResults, setBangumiResults] = useState<any[]>([])
  const [timeline, setTimeline] = useState<any[]>([])
  const [weekly, setWeekly] = useState<any[]>([])
  const [dream, setDream] = useState<any>(null)
  const [dm, setDm] = useState<any>(null)
  const [dynSync, setDynSync] = useState<any>(null)
  const [cmt, setCmt] = useState<any>(null)
  const [dreamStart, setDreamStart] = useState('23:30')
  const [dreamEnd, setDreamEnd] = useState('07:30')
  const [sharePreview, setSharePreview] = useState<any>(null)
  const [extraBusy, setExtraBusy] = useState('')
  const [foldOpen, setFoldOpen] = useState<Record<string, boolean>>({})
  const [scoreFilter, setScoreFilter] = useState('all')
  const [moodFilter, setMoodFilter] = useState('all')
  const [pickFilter, setPickFilter] = useState('all')

  const prevStatus = useRef('')
  const prevRunning = useRef(false)

  const loadHistory = useCallback(async () => {
    try {
      const r: any = await fmGet('/api/v2/bili/history?limit=48&lite=1', 15000)
      if (r) {
        setRecords(Array.isArray(r.records) ? r.records : [])
        setActions(Array.isArray(r.actions) ? r.actions : [])
        if (r.stats) setStats(r.stats)
      }
    } catch {}
  }, [])

  const loadAutoCfg = useCallback(async () => {
    try {
      const r: any = await fmGet('/api/v2/bili/auto/config', 10000)
      if (r) {
        setAutoCfg(r)
        setWatchKwInput((prev) => prev || r.watch_keywords || '')
        if (prevRunning.current && !r.running_auto) loadHistory()
        prevRunning.current = Boolean(r.running_auto)
      }
    } catch {}
  }, [loadHistory])

  const loadStatus = useCallback(async (live?: boolean) => {
    try {
      const r: any = await fmGet('/api/v2/bili/status' + (live ? '?live=1' : ''), 12000)
      if (r) {
        setSt(r)
        if (r.status === 'waiting_qr' || r.status === 'scanned' || r.status === 'logged_out') {
          setShowAuth(true)
        } else if (prevStatus.current && prevStatus.current !== 'logged_in' && r.logged_in) {
          toast.success(`B 站小号已登录：${r.nickname || '成功'}`)
          setShowAuth(false)
        }
        prevStatus.current = r.status || ''
      }
    } catch {}
  }, [])

  const loadExtra = useCallback(async () => {
    try {
      const [p, b, w, s, d, dmRes, dynRes, cmtRes]: any[] = await Promise.all([
        fmGet('/api/v2/bili/profile', 12000).catch(() => null),
        fmGet('/api/v2/bili/bangumi/list', 12000).catch(() => null),
        fmGet('/api/v2/bili/weekly/list', 12000).catch(() => null),
        fmGet('/api/v2/bili/share/preview', 12000).catch(() => null),
        fmGet('/api/v2/bili/dream/state', 12000).catch(() => null),
        fmGet('/api/v2/bili/dm/list', 12000).catch(() => null),
        fmGet('/api/v2/bili/dynsync/list', 12000).catch(() => null),
        fmGet('/api/v2/bili/cmt/list', 12000).catch(() => null),
      ])
      if (p?.profile) {
        setProfile(p.profile)
        setProfileSummary((prev: string) => prev || p.profile.summary || '')
        setProfileKw((prev: string) => prev || (p.profile.like_keywords || []).join('、'))
      }
      if (b) setBangumi(Array.isArray(b.items) ? b.items : [])
      if (w) setWeekly(Array.isArray(w.items) ? w.items : [])
      if (s) setSharePreview(s)
      if (dmRes) setDm(dmRes)
      if (dynRes) setDynSync(dynRes)
      if (cmtRes) setCmt(cmtRes)
      if (d) {
        setDream(d)
        if (d.config?.sleep_start) setDreamStart(d.config.sleep_start)
        if (d.config?.sleep_end) setDreamEnd(d.config.sleep_end)
      }
    } catch {}
  }, [])

  const toggleDm = async () => {
    setExtraBusy('dmcfg')
    try {
      await fmPost('/api/v2/bili/auto/config', { dm_enabled: !dm?.enabled }, 15000)
      const r: any = await fmGet('/api/v2/bili/dm/list', 12000).catch(() => null)
      if (r) setDm(r)
      toast.success(!dm?.enabled ? 'B站私信回复已开启' : 'B站私信回复已关闭')
    } catch (e: any) { toast.error(e.message) } finally { setExtraBusy('') }
  }

  const pollDm = async () => {
    setExtraBusy('dmpoll')
    try {
      await fmPost('/api/v2/bili/dm/poll', {}, 40000)
      const r: any = await fmGet('/api/v2/bili/dm/list', 12000).catch(() => null)
      if (r) setDm(r)
      toast.success('已检查一遍私信')
    } catch (e: any) { toast.error(e.message) } finally { setExtraBusy('') }
  }


  const toggleSocial = async (kind: 'dyn' | 'cmt') => {
    const cur = kind === 'dyn' ? dynSync : cmt
    const key = kind === 'dyn' ? 'dyn_sync_enabled' : 'cmt_reply_enabled'
    const listPath = kind === 'dyn' ? '/api/v2/bili/dynsync/list' : '/api/v2/bili/cmt/list'
    setExtraBusy(kind + 'cfg')
    try {
      await fmPost('/api/v2/bili/auto/config', { [key]: !cur?.enabled }, 15000)
      const r: any = await fmGet(listPath, 12000).catch(() => null)
      if (r) (kind === 'dyn' ? setDynSync : setCmt)(r)
      toast.success(!cur?.enabled ? '已开启' : '已关闭')
    } catch (e: any) { toast.error(e.message) } finally { setExtraBusy('') }
  }

  const pollSocial = async (kind: 'dyn' | 'cmt') => {
    const base = kind === 'dyn' ? '/api/v2/bili/dynsync' : '/api/v2/bili/cmt'
    setExtraBusy(kind + 'poll')
    try {
      await fmPost(base + '/poll', {}, 40000)
      const r: any = await fmGet(base + '/list', 12000).catch(() => null)
      if (r) (kind === 'dyn' ? setDynSync : setCmt)(r)
      toast.success('已检查一遍')
    } catch (e: any) { toast.error(e.message) } finally { setExtraBusy('') }
  }

  const saveProfile = async () => {
    setExtraBusy('profile')
    try {
      const r: any = await fmPost('/api/v2/bili/profile', { summary: profileSummary, like_keywords: profileKw }, 15000)
      if (r?.profile) setProfile(r.profile)
      toast.success('口味画像已保存，挑片立刻按新口味来')
    } catch (e: any) { toast.error(e.message) } finally { setExtraBusy('') }
  }

  const searchBangumi = async () => {
    if (!bangumiKw.trim()) { toast.error('先输入番名'); return }
    setExtraBusy('bgsearch')
    try {
      const r: any = await fmGet('/api/v2/bili/bangumi/search?q=' + encodeURIComponent(bangumiKw.trim()), 20000)
      setBangumiResults(Array.isArray(r?.results) ? r.results : [])
      if (!r?.results?.length) toast.info('没搜到这部番')
    } catch (e: any) { toast.error(e.message) } finally { setExtraBusy('') }
  }

  const addBangumi = async (seasonId: number) => {
    setExtraBusy('bgadd' + seasonId)
    try {
      const r: any = await fmPost('/api/v2/bili/bangumi/add', { season_id: seasonId }, 30000)
      toast.success(r?.message || '已加入追番')
      setBangumiResults((prev) => prev.map((x) => x.season_id === seasonId ? { ...x, followed: true } : x))
      loadExtra()
    } catch (e: any) { toast.error(e.message) } finally { setExtraBusy('') }
  }

  const watchBangumi = async (seasonId: number) => {
    setExtraBusy('bgwatch' + seasonId)
    try {
      const r: any = await fmPost('/api/v2/bili/bangumi/watch', { season_id: seasonId }, 60000)
      toast.success(`看完第${r?.entry?.ep_title || '?'}话，观后感已存入番剧记忆`)
      loadExtra()
    } catch (e: any) { toast.error(e.message) } finally { setExtraBusy('') }
  }

  const checkBangumi = async () => {
    setExtraBusy('bgcheck')
    try {
      const r: any = await fmPost('/api/v2/bili/bangumi/check', {}, 40000)
      if (r?.items) setBangumi(r.items)
      toast.success(r?.notices?.length ? `有更新：${r.notices.map((n: any) => n.title).join('、')}` : '追的番暂无新集')
    } catch (e: any) { toast.error(e.message) } finally { setExtraBusy('') }
  }

  const loadTimeline = async () => {
    setExtraBusy('timeline')
    try {
      const r: any = await fmGet('/api/v2/bili/bangumi/timeline', 20000)
      setTimeline(Array.isArray(r?.days) ? r.days : [])
    } catch (e: any) { toast.error(e.message) } finally { setExtraBusy('') }
  }

  const genWeekly = async () => {
    setExtraBusy('weekly')
    try {
      const r: any = await fmPost('/api/v2/bili/weekly/generate', { force: true }, 70000)
      if (r?.items) setWeekly(r.items)
      toast.success('周记已生成')
      loadExtra()
    } catch (e: any) { toast.error(e.message) } finally { setExtraBusy('') }
  }

  const genDream = async () => {
    setExtraBusy('dream')
    try {
      const r: any = await fmPost('/api/v2/bili/dream/generate', {}, 70000)
      if (r?.ok === false) throw new Error(r?.error || '生成失败')
      toast.success(r?.skipped ? (r?.message || '今天的梦已经做过了') : `梦已生成：《${r?.entry?.title || ''}》`)
      loadExtra()
    } catch (e: any) { toast.error(e.message) } finally { setExtraBusy('') }
  }

  const saveDreamCfg = async (patch: Record<string, any>) => {
    setExtraBusy('dreamcfg')
    try {
      const r: any = await fmPost('/api/v2/bili/dream/config', patch, 15000)
      if (r?.ok === false) throw new Error(r?.error || '保存失败')
      if (r) setDream(r)
      toast.success('睡眠设置已保存')
    } catch (e: any) { toast.error(e.message) } finally { setExtraBusy('') }
  }

  const refreshAll = useCallback(async () => {
    await Promise.all([loadStatus(true), loadAutoCfg(), loadHistory(), loadExtra()])
  }, [loadStatus, loadAutoCfg, loadHistory, loadExtra])

  useEffect(() => {
    refreshAll()
    fmGet('/api/v2/groups').then((g: any) => {
      const arr = (Array.isArray(g) ? g : (g?.groups || g?.items || [])).filter((x: any) => x.platform !== 'private' && x.kind !== 'private')
      setGroups(arr)
      if (arr.length && !shareGid) setShareGid(String(arr[0].group_id || arr[0].id || ''))
    }).catch(() => {})
  }, [refreshAll])

  useEffect(() => {
    const fast = st?.status === 'waiting_qr' || st?.status === 'scanned' || autoCfg?.running_auto
    const timer = setInterval(() => {
      if (st?.status === 'waiting_qr' || st?.status === 'scanned') loadStatus(false)
      if (autoCfg?.running_auto) loadAutoCfg()
    }, fast ? 2500 : 25000)
    return () => clearInterval(timer)
  }, [st?.status, autoCfg?.running_auto, loadStatus, loadAutoCfg])

  useEffect(() => {
    const t = setInterval(() => { loadAutoCfg(); loadHistory() }, 30000)
    return () => clearInterval(t)
  }, [loadAutoCfg, loadHistory])

  const startQr = async () => {
    setBusy(true)
    try {
      const r: any = await fmPost('/api/v2/bili/login', {}, 15000)
      setSt(r)
      prevStatus.current = r?.status || 'waiting_qr'
      setShowAuth(true)
      toast.info('二维码已生成，请使用手机哔哩哔哩 App 扫码')
    } catch (e: any) {
      toast.error('生成二维码失败：' + e.message)
    } finally {
      setBusy(false)
    }
  }

  const importCookies = async () => {
    const raw = cookieText.trim()
    if (!raw) { toast.error('请先粘贴 B 站 Cookie'); return }
    setBusy(true)
    try {
      const r: any = await fmPost('/api/v2/bili/cookies/import', { cookie_text: raw }, 20000)
      setSt(r)
      if (r?.logged_in) {
        toast.success(`导入成功：${r.nickname || '已登录'}`)
        setCookieText('')
        setShowAuth(false)
      }
    } catch (e: any) {
      toast.error('导入失败：' + e.message)
    } finally {
      setBusy(false)
    }
  }

  const logout = async () => {
    setBusy(true)
    try {
      const r: any = await fmPost('/api/v2/bili/logout', {}, 12000)
      setSt(r)
      toast.success('已退出 B 站小号，切回免登录公开浏览')
    } catch (e: any) {
      toast.error(e.message)
    } finally {
      setBusy(false)
    }
  }

  const updateAutoCfg = async (patch: Record<string, any>, okMsg?: string) => {
    try {
      const r: any = await fmPost('/api/v2/bili/auto/config', patch, 12000)
      if (r) setAutoCfg(r)
      if (okMsg) toast.success(okMsg)
    } catch (e: any) {
      toast.error('保存配置失败：' + e.message)
    }
  }

  const triggerAutoNow = async () => {
    try {
      await fmPost('/api/v2/bili/auto/run', {}, 12000)
      toast.success('已启动一轮 B 站巡航，完成后自动写入手账')
      setTimeout(loadAutoCfg, 1000)
      setTimeout(loadHistory, 7000)
    } catch (e: any) {
      toast.error(e.message)
    }
  }

  const browseNow = async (mode: 'hot' | 'search' | 'inspect') => {
    const q = browseKw.trim()
    if (mode !== 'hot' && !q) {
      toast.error('请输入搜索关键词、BV 号或 B 站链接')
      return
    }
    setBrowsing(true)
    try {
      const effMode = /BV[0-9A-Za-z]{10}|b23\.tv|bilibili\.com/i.test(q) && mode !== 'hot' ? 'inspect' : mode
      const r: any = await fmPost('/api/v2/bili/browse', {
        mode: effMode,
        query: effMode === 'hot' ? '' : q,
        count: effMode === 'inspect' ? 1 : 2,
        source: 'manual',
      }, 55000)
      if (r?.ok === false) throw new Error(r?.message || r?.error || '抓取失败')
      toast.success(`已查看并收录 ${r?.count || 0} 条 B 站视频`)
      if (effMode !== 'hot') setBrowseKw('')
      loadHistory()
    } catch (e: any) {
      toast.error('冲浪失败：' + e.message)
    } finally {
      setBrowsing(false)
    }
  }

  const submitComment = async () => {
    if (!cmtTarget.trim() || !cmtText.trim()) {
      toast.error('请填写目标 BV 号/链接和评论内容')
      return
    }
    setWriting(true)
    try {
      const r: any = await fmPost('/api/v2/bili/action/comment', {
        target: cmtTarget.trim(),
        message: cmtText.trim(),
        source: 'admin',
      }, 20000)
      toast.success(r?.message || 'B 站评论发送成功')
      setCmtText('')
      await Promise.all([loadAutoCfg(), loadHistory()])
    } catch (e: any) {
      toast.error(e.message)
    } finally {
      setWriting(false)
    }
  }

  const submitDynamic = async () => {
    if (!dynText.trim()) {
      toast.error('请填写要发布的 B 站动态正文')
      return
    }
    setWriting(true)
    try {
      const r: any = await fmPost('/api/v2/bili/action/dynamic', {
        text: dynText.trim(),
        source: 'admin',
      }, 20000)
      toast.success(r?.message || 'B 站动态发布成功')
      setDynText('')
      await Promise.all([loadAutoCfg(), loadHistory()])
    } catch (e: any) {
      toast.error(e.message)
    } finally {
      setWriting(false)
    }
  }

  const deleteRecord = async (id: string) => {
    try {
      await fmPost('/api/v2/bili/history/delete', { id }, 12000)
      setRecords((prev) => prev.filter((r) => r.id !== id))
      toast.success('已删除记录')
    } catch (e: any) {
      toast.error(e.message)
    }
  }

  const clearHistory = async () => {
    if (!(await confirmAsk('清空全部 B 站手账记录？', '清空后不可恢复（已生成的 QQ 长期记忆不受影响）', true))) return
    setBusy(true)
    try {
      await fmPost('/api/v2/bili/history/delete', { all: true }, 12000)
      setRecords([])
      toast.success('已清空 B 站观看手账')
    } catch (e: any) {
      toast.error(e.message)
    } finally {
      setBusy(false)
    }
  }

  const shareToQQ = async () => {
    if (!shareTarget || !shareGid) return
    setSharing(true)
    try {
      const text = `刚在 B 站刷到个有意思的视频：\n@${shareTarget.author}《${shareTarget.title}》`
        + (shareTarget.comment ? `\n${shareTarget.comment}` : '')
        + (shareTarget.url ? `\n${shareTarget.url}` : '')
      const r: any = await fmPost('/api/v2/actions/run', {
        name: 'send_message',
        kind: 'group',
        chat_id: shareGid,
        text,
      }, 15000)
      if (r?.ok === false) throw new Error(r?.error || '发送失败')
      toast.success(`已分享到 QQ 群 ${shareGid}`)
      setShareTarget(null)
    } catch (e: any) {
      toast.error('发送失败：' + e.message)
    } finally {
      setSharing(false)
    }
  }

  const filteredRecords = useMemo(() => {
    const q = kwFilter.trim().toLowerCase()
    const seen = new Set<string>()
    return records.filter((r) => {
      const key = String(r.bvid || `${r.author || ''}|${String(r.title || '').trim()}`)
      if (seen.has(key)) return false
      seen.add(key)
      if (srcFilter !== 'all' && r.source !== srcFilter) return false
      if (moodFilter !== 'all' && r.mood !== moodFilter) return false
      if (pickFilter !== 'all' && !String(r.pick_source || '').startsWith(pickFilter)) return false
      if (scoreFilter === 'high' && !(r.score != null && r.score >= 8)) return false
      if (scoreFilter === 'mid' && !(r.score != null && r.score >= 6 && r.score < 8)) return false
      if (scoreFilter === 'low' && !(r.score != null && r.score < 6)) return false
      if (scoreFilter === 'unscored' && r.score != null) return false
      if (!q) return true
      return [r.author, r.title, r.comment, r.query, r.bvid, r.tname, r.mood, r.pick_reason].some((f) => String(f || '').toLowerCase().includes(q))
    })
  }, [records, srcFilter, kwFilter, scoreFilter, moodFilter, pickFilter])

  const moodOptions = useMemo(() => Array.from(new Set(records.map((r) => r.mood).filter(Boolean))), [records])

  const fmtClock = (ts?: number) => {
    if (!ts) return '—'
    const d = new Date(ts * 1000)
    return `${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}`
  }

  const fmtCount = (n?: number) => {
    const v = Number(n || 0)
    if (v >= 10000) return (v / 10000).toFixed(1).replace(/\.0$/, '') + '万'
    return String(v)
  }

  const srcBadge = (s: string) => {
    if (s === 'auto') return { label: '自主巡航', cls: 'bg-sky-600/90 text-white' }
    if (s === 'qq') return { label: 'QQ 唤起', cls: 'bg-emerald-600/90 text-white' }
    return { label: '手动探索', cls: 'bg-zinc-800/85 text-white' }
  }

  // 无数据卡折叠成一行，点开才展开完整卡（含开关）
  const foldBar = (key: string, title: string, hint: string) => (
    <button type='button' onClick={() => setFoldOpen((p) => ({ ...p, [key]: true }))}
      className='flex w-full items-center gap-2 rounded-xl border bg-card px-4 py-3 text-left text-sm hover:bg-muted/40'>
      <span className='font-semibold'>{title}</span>
      <span className='min-w-0 flex-1 truncate text-xs text-muted-foreground'>{hint}</span>
      <span className='shrink-0 text-xs text-muted-foreground'>暂无数据 ▸ 展开</span>
    </button>
  )
  const foldWrap = (key: string, empty: boolean, title: string, hint: string, card: any) =>
    empty && !foldOpen[key] ? foldBar(key, title, hint) : card

  return (
    <div className='space-y-4'>
      <PageHeader
        title='B站冲浪中心'
        desc='无需重型浏览器，免登录即可刷 B 站热门与看懂群里 BV/b23.tv 链接；扫码接入小号后解锁 AI 字幕与安全限流互动'
        actions={
          <div className='flex flex-wrap items-center gap-2'>
            <Button variant='outline' size='sm' onClick={refreshAll}>
              <RefreshCw className='mr-1.5 size-3.5' />刷新全部
            </Button>
            {st?.logged_in && (
              <Button variant='destructive' size='sm' disabled={busy} onClick={logout}>退出小号</Button>
            )}
          </div>
        }
      />

      {/* 1. 顶部账号与状态条 */}
      <Card>
        <CardContent className='flex flex-wrap items-center justify-between gap-3 py-3.5'>
          <div className='flex flex-wrap items-center gap-3'>
            <div className='flex items-center gap-2'>
              <span className={`inline-block size-2.5 rounded-full ${st?.logged_in ? 'bg-emerald-500 animate-pulse' : st?.status === 'logged_out' ? 'bg-destructive' : 'bg-sky-500'}`} />
              <span className='text-sm font-semibold'>
                {st?.logged_in
                  ? `B 站小号已在线 · ${st.nickname || '已登录'}（Lv${st.level ?? 0}）`
                  : st?.status === 'logged_out'
                    ? 'B 站 Cookie 已失效（公开浏览仍可用）'
                    : '免登录公开冲浪已就绪'}
              </span>
            </div>
            <div className='flex flex-wrap items-center gap-1.5 text-[11px]'>
              <Badge variant='secondary'>累计 {stats.total || 0} 条</Badge>
              <Badge variant='secondary'>今日 {stats.today || 0} 条</Badge>
              <Badge variant='outline'>自主 {stats.auto || 0}</Badge>
              <Badge variant='outline'>QQ 唤起 {stats.qq || 0}</Badge>
              <Badge variant='outline'>今日互动 {autoCfg?.write_count_today || 0}/{autoCfg?.write_daily_limit || 6}</Badge>
            </div>
          </div>
          <Button size='sm' variant='outline' className='h-7 text-xs' onClick={() => setShowAuth((v) => !v)}>
            <Tv className='mr-1.5 size-3.5' />{showAuth ? '收起小号面板' : (st?.logged_in ? '管理 / 重登小号' : '扫码接入 B 站小号')}
          </Button>
        </CardContent>
      </Card>

      {/* 可折叠 B 站扫码 & Cookie 接入面板 */}
      {showAuth && (
        <Card>
          <CardHeader className='flex flex-row flex-wrap items-center justify-between gap-2 pb-3'>
            <div>
              <CardTitle className='text-sm font-semibold'>B 站小号登录（解锁 AI 字幕 / 发动态 / 发评论）</CardTitle>
              <CardDescription className='text-xs'>{st?.message}</CardDescription>
            </div>
            <div className='flex items-center gap-1 rounded-lg border bg-muted/40 p-0.5'>
              <button type='button' onClick={() => setAuthTab('qr')}
                className={`rounded-md px-2.5 py-1 text-xs font-medium transition ${authTab === 'qr' ? 'bg-background shadow-sm text-foreground' : 'text-muted-foreground hover:text-foreground'}`}>
                <QrCode className='mr-1 inline size-3.5' />B站扫码登录（推荐）
              </button>
              <button type='button' onClick={() => setAuthTab('cookie')}
                className={`rounded-md px-2.5 py-1 text-xs font-medium transition ${authTab === 'cookie' ? 'bg-background shadow-sm text-foreground' : 'text-muted-foreground hover:text-foreground'}`}>
                <Cookie className='mr-1 inline size-3.5' />粘贴 Cookie
              </button>
            </div>
          </CardHeader>
          <CardContent className='space-y-3'>
            {authTab === 'qr' ? (
              <div className='flex flex-col items-center gap-3'>
                {st?.qr_data_url && !st?.logged_in ? (
                  <div className='flex flex-col items-center gap-2'>
                    <img src={st.qr_data_url} alt='B站扫码二维码' className='size-48 rounded-xl border bg-white p-2 shadow-sm' />
                    <span className='text-xs text-muted-foreground'>
                      {st?.status === 'scanned' ? '✅ 已扫码，请在手机哔哩哔哩 App 点「确认登录」' : '请用手机哔哩哔哩 App 扫一扫'}
                    </span>
                  </div>
                ) : (
                  <div className='flex h-36 w-full max-w-md items-center justify-center rounded-xl border border-dashed text-xs text-muted-foreground text-center px-4'>
                    点击下方按钮直接生成 B 站官方登录二维码，扫码确认后自动保存 `SESSDATA` 与 `bili_jct`
                  </div>
                )}
                <Button size='sm' disabled={busy} onClick={startQr}>
                  {busy ? '生成中…' : (st?.qr_data_url ? '刷新二维码' : '生成 B 站扫码二维码')}
                </Button>
              </div>
            ) : (
              <div className='grid gap-3 md:grid-cols-2'>
                <div className='rounded-xl border bg-muted/25 p-3 text-xs text-muted-foreground space-y-1.5 leading-relaxed'>
                  <div className='font-semibold text-foreground'>手动导入说明：</div>
                  <div>1. 在电脑浏览器登录 <span className='font-mono text-foreground'>www.bilibili.com</span>；</div>
                  <div>2. 用 Cookie-Editor 导出 JSON，或按 F12 复制请求头完整 <span className='font-mono text-foreground'>Cookie:</span>（需含 <span className='font-mono text-foreground'>SESSDATA</span> 与 <span className='font-mono text-foreground'>bili_jct</span>）；</div>
                  <div>3. 粘贴到右侧点「验证并启用」。</div>
                </div>
                <div className='flex flex-col gap-2'>
                  <Textarea rows={4} value={cookieText} onChange={(e) => setCookieText(e.target.value)}
                    placeholder='粘贴 JSON 或 Cookie 字符串…' className='font-mono text-xs flex-1 min-w-0' />
                  <div className='flex justify-end'>
                    <Button size='sm' disabled={busy} onClick={importCookies}>
                      {busy ? '校验中…' : '验证并启用 Cookie'}
                    </Button>
                  </div>
                </div>
              </div>
            )}
          </CardContent>
        </Card>
      )}

      {/* 2. 自主巡航 + 即时冲浪 */}
      <div className='grid gap-4 lg:grid-cols-12'>
        <Card className='lg:col-span-7'>
          <CardHeader className='flex flex-row flex-wrap items-center justify-between gap-2 pb-3'>
            <div className='flex items-center gap-2'>
              <Bot className='size-4 text-primary' />
              <div>
                <CardTitle className='text-sm font-semibold'>FM 自主巡航刷 B 站</CardTitle>
                <CardDescription className='text-xs'>无需登录即可定时逛 B 站热门或指定分区关键词，沉淀观后感手账</CardDescription>
              </div>
            </div>
            <Button size='sm' variant={autoCfg?.enabled ? 'default' : 'outline'} className='h-7 text-xs'
              onClick={() => updateAutoCfg({ enabled: !autoCfg?.enabled }, !autoCfg?.enabled ? '已开启 B 站定时巡航' : '已暂停 B 站定时巡航')}>
              {autoCfg?.enabled ? '自主巡航：已开启' : '自主巡航：已暂停'}
            </Button>
          </CardHeader>
          <CardContent className='space-y-3'>
            <div className='flex flex-wrap items-center justify-between gap-2 rounded-xl border bg-muted/25 p-3'>
              <div className='flex flex-wrap items-center gap-1.5 text-xs'>
                <span className='text-muted-foreground inline-flex items-center gap-1'><Clock className='size-3.5' />间隔：</span>
                {[30, 60, 120, 240].map((m) => (
                  <Button key={m} size='sm' variant={Number(autoCfg?.interval_min) === m ? 'default' : 'outline'} className='h-6 px-2 text-[11px]'
                    onClick={() => updateAutoCfg({ interval_min: m }, `巡航频率设为每 ${m} 分钟`)}>
                    {m >= 60 ? `${m / 60} 小时` : `${m} 分钟`}
                  </Button>
                ))}
              </div>
              <div className='flex items-center gap-1 text-xs'>
                <span className='text-muted-foreground'>每轮：</span>
                {[1, 2, 3].map((n) => (
                  <Button key={n} size='sm' variant={Number(autoCfg?.count) === n ? 'default' : 'outline'} className='h-6 px-2 text-[11px]'
                    onClick={() => updateAutoCfg({ count: n }, `每轮看 ${n} 条视频`)}>{n} 条</Button>
                ))}
              </div>
            </div>

            <div className='flex flex-wrap items-center gap-2 rounded-xl border bg-muted/15 px-3 py-2 text-xs'>
              <span className='text-muted-foreground'>巡航频道：</span>
              <Button size='sm' variant={autoCfg?.watch_mode !== 'search' ? 'default' : 'outline'} className='h-6 px-2.5 text-[11px]'
                onClick={() => updateAutoCfg({ watch_mode: 'hot' }, '已切换为逛全站综合热门')}>全站综合热门</Button>
              <Button size='sm' variant={autoCfg?.watch_mode === 'search' ? 'default' : 'outline'} className='h-6 px-2.5 text-[11px]'
                onClick={() => updateAutoCfg({ watch_mode: 'search' }, '已切换为按兴趣关键词探索')}>按关键词轮巡</Button>
              {autoCfg?.watch_mode === 'search' && (
                <div className='flex flex-1 min-w-[180px] items-center gap-1.5'>
                  <Input value={watchKwInput} onChange={(e) => setWatchKwInput(e.target.value)} placeholder='AI,科技（逗号分隔）' className='h-6 text-xs' />
                  <Button size='sm' variant='outline' className='h-6 px-2 text-[11px]'
                    onClick={() => updateAutoCfg({ watch_keywords: watchKwInput }, '已保存巡航关键词')}>保存</Button>
                </div>
              )}
            </div>

            <div className='flex flex-wrap items-center justify-between gap-2 rounded-xl border bg-muted/15 px-3 py-2 text-xs'>
              <Button size='sm' variant={autoCfg?.quiet_hours !== false ? 'default' : 'outline'} className='h-6 px-2.5 text-[11px]'
                onClick={() => updateAutoCfg({ quiet_hours: !(autoCfg?.quiet_hours !== false) }, autoCfg?.quiet_hours !== false ? '已关闭夜间休眠' : '已开启夜间休眠 01:30-07:30')}>
                <Moon className='mr-1 size-3' />夜间休眠：{autoCfg?.quiet_hours !== false ? '开' : '关'}
              </Button>
              <div className='flex flex-wrap items-center gap-1.5'>
                <Button size='sm' variant={autoCfg?.auto_comment_enabled ? 'default' : 'outline'} className='h-6 px-2.5 text-[11px]'
                  onClick={() => {
                    const nextOn = !autoCfg?.auto_comment_enabled
                    if (nextOn && !autoCfg?.write_enabled) {
                      toast.warning('请先开启下方「小号互动」总开关，巡航才会自动发评')
                    }
                    updateAutoCfg(
                      nextOn ? { auto_comment_enabled: true, auto_comment_last_error: '' } : { auto_comment_enabled: false },
                      nextOn ? '已开启巡航顺手自动评论' : '已关闭巡航自动评论'
                    )
                  }}>
                  <MessageSquare className='mr-1 size-3' />巡航自动评论：{autoCfg?.auto_comment_enabled ? '开' : '关'}
                </Button>
                <Button size='sm' variant={autoCfg?.auto_share_enabled ? 'default' : 'outline'} className='h-6 px-2.5 text-[11px]'
                  onClick={() => updateAutoCfg({ auto_share_enabled: !autoCfg?.auto_share_enabled }, autoCfg?.auto_share_enabled ? '已关闭定时冒泡发群' : '已开启定时摘要发群')}>
                  <Send className='mr-1 size-3' />定时摘要发群：{autoCfg?.auto_share_enabled ? '开' : '关'}
                </Button>
              </div>
            </div>

            {autoCfg?.auto_comment_enabled && (
              <div className='flex flex-wrap items-center justify-between gap-2 rounded-xl border border-primary/25 bg-primary/5 px-3 py-2 text-xs'>
                <div className='text-[11px] text-muted-foreground leading-relaxed'>
                  <span className='font-medium text-foreground'>巡航顺手留评</span>：定时与立即刷一轮均会选 1 条未评视频发 1 句观后感短评，遇风控自动熔断关闭
                  {(!st?.logged_in || !autoCfg?.write_enabled) && (
                    <span className='ml-1.5 text-amber-600 dark:text-amber-400'>（需已登录小号且开启下方小号互动）</span>
                  )}
                </div>
                <div className='flex items-center gap-1.5'>
                  <span className='text-muted-foreground'>每日上限：</span>
                  {[1, 2, 3].map((lim) => (
                    <Button key={lim} size='sm' variant={Number(autoCfg?.auto_comment_daily_limit || 2) === lim ? 'default' : 'outline'} className='h-6 px-2 text-[11px]'
                      onClick={() => updateAutoCfg({ auto_comment_daily_limit: lim }, `每日巡航自动评上限设为 ${lim} 条`)}>{lim} 条</Button>
                  ))}
                  <Badge variant='secondary' className='text-[10px] font-mono'>
                    今日 {autoCfg?.auto_comment_count_today || 0}/{autoCfg?.auto_comment_daily_limit || 2}
                  </Badge>
                </div>
              </div>
            )}

            {autoCfg?.auto_share_enabled && (
              <div className='flex flex-wrap items-center justify-between gap-2 rounded-xl border border-primary/25 bg-primary/5 px-3 py-2 text-xs'>
                <div className='flex items-center gap-2'>
                  <span className='text-muted-foreground'>目标群：</span>
                  <select value={String(autoCfg?.auto_share_group_id || '')}
                    onChange={(e) => updateAutoCfg({ auto_share_group_id: e.target.value }, '已保存主动冒泡目标群')}
                    className='h-7 rounded-md border bg-background px-2 text-xs'>
                    <option value=''>请选择 QQ 群…</option>
                    {groups.map((g: any) => {
                      const gid = String(g.group_id || g.id || '')
                      return <option key={gid} value={gid}>{g.name || g.group_name || `群聊 ${gid}`}（{gid}）</option>
                    })}
                  </select>
                </div>
                <div className='flex items-center gap-1.5'>
                  <span className='text-muted-foreground'>每日上限：</span>
                  {[1, 2, 3].map((lim) => (
                    <Button key={lim} size='sm' variant={Number(autoCfg?.auto_share_daily_limit || 2) === lim ? 'default' : 'outline'} className='h-6 px-2 text-[11px]'
                      onClick={() => updateAutoCfg({ auto_share_daily_limit: lim }, `每日冒泡上限设为 ${lim} 条`)}>{lim} 条</Button>
                  ))}
                  <Badge variant='secondary' className='text-[10px] font-mono'>
                    今日 {autoCfg?.auto_share_sent_today || 0}/{autoCfg?.auto_share_daily_limit || 2}
                  </Badge>
                </div>
              </div>
            )}

            <div className='flex flex-wrap items-center justify-between gap-2 text-xs'>
              <div className='text-muted-foreground space-x-3'>
                <span>上次：<b className='text-foreground font-mono'>{fmtClock(autoCfg?.last_run_at)}</b></span>
                <span>下次：<b className='text-foreground font-mono'>{autoCfg?.enabled ? fmtClock(autoCfg?.next_run_at) : '已暂停'}</b></span>
              </div>
              <Button size='sm' className='h-7 text-xs' disabled={Boolean(autoCfg?.running_auto)} onClick={triggerAutoNow}>
                <Play className='mr-1.5 size-3' />{autoCfg?.running_auto ? '正在刷 B 站…' : '立即刷一轮'}
              </Button>
            </div>
            {autoCfg?.last_error && (
              <div className='rounded-lg border border-amber-500/40 bg-amber-500/10 px-3 py-1.5 text-[11px] text-amber-700 dark:text-amber-300'>
                最近提示：{autoCfg.last_error}
              </div>
            )}
          </CardContent>
        </Card>

        <Card className='lg:col-span-5'>
          <CardHeader className='pb-3'>
            <div className='flex items-center gap-2'>
              <Search className='size-4 text-primary' />
              <div>
                <CardTitle className='text-sm font-semibold'>即时冲浪与视频解析</CardTitle>
                <CardDescription className='text-xs'>输入关键词、BV号或 b23.tv 链接，立即抓取封面、弹幕、热评与字幕写入手账</CardDescription>
              </div>
            </div>
          </CardHeader>
          <CardContent className='space-y-3'>
            <div className='flex gap-2'>
              <Input value={browseKw} onChange={(e) => setBrowseKw(e.target.value)}
                onKeyDown={(e) => { if (e.key === 'Enter') browseNow('search') }}
                placeholder='关键词 / BV 号 / 链接' className='h-8 min-w-0 text-xs' />
              <Button size='sm' className='h-8 text-xs shrink-0' disabled={browsing} onClick={() => browseNow('search')}>
                {browsing ? '抓取中…' : '搜 / 解析'}
              </Button>
            </div>
            <div className='flex items-center justify-between gap-2 rounded-xl border bg-muted/20 p-2.5 text-xs text-muted-foreground'>
              <div className='leading-relaxed'>
                <div className='font-medium text-foreground'>群聊已自动联动</div>
                <div>群友在 QQ 丢 `BV号` 或 `b23.tv` 链接时，FM 会自动看懂封面、弹幕、字幕与热评再接话，不会乱猜。</div>
              </div>
              <Button size='sm' variant='outline' className='h-7 shrink-0 text-xs' disabled={browsing} onClick={() => browseNow('hot')}>
                刷热门 2 条
              </Button>
            </div>
          </CardContent>
        </Card>
      </div>

      {/* 3. 小号互动与防风控保护 */}
      <Card>
        <CardHeader className='flex flex-row flex-wrap items-center justify-between gap-2 pb-3'>
          <div className='flex items-center gap-2'>
            <ShieldCheck className='size-4 text-primary' />
            <div>
              <CardTitle className='text-sm font-semibold'>B 站小号互动（发评论 / 发动态 · 防阿瓦隆限流保护）</CardTitle>
              <CardDescription className='text-xs'>
                需先扫码接入小号（建议已实名 Lv2+ 账号防吞评）；已开启写保护总开关、冷却间隔与每日上限，且群里只有主人确认后才可调动
              </CardDescription>
            </div>
          </div>
          <Button size='sm' variant={autoCfg?.write_enabled ? 'default' : 'outline'} className='h-7 text-xs'
            onClick={() => updateAutoCfg({ write_enabled: !autoCfg?.write_enabled }, !autoCfg?.write_enabled ? '已开启 B 站发评/动态总开关' : '已关闭 B 站发评/动态总开关')}>
            {autoCfg?.write_enabled ? '小号互动：已开启' : '小号互动：已锁定'}
          </Button>
        </CardHeader>
        <CardContent className='space-y-3'>
          <div className='grid gap-4 lg:grid-cols-12'>
            <div className='lg:col-span-5 space-y-2.5 rounded-xl border bg-muted/20 p-3 text-xs'>
              <div className='flex items-center justify-between'>
                <span className='text-muted-foreground'>每日写上限：</span>
                <div className='flex gap-1'>
                  {[3, 6, 10].map((lim) => (
                    <Button key={lim} size='sm' variant={Number(autoCfg?.write_daily_limit || 6) === lim ? 'default' : 'outline'} className='h-6 px-2 text-[11px]'
                      onClick={() => updateAutoCfg({ write_daily_limit: lim }, `每日互动上限设为 ${lim} 条`)}>{lim} 条</Button>
                  ))}
                </div>
              </div>
              <div className='flex items-center justify-between'>
                <span className='text-muted-foreground'>最小冷却间隔：</span>
                <div className='flex gap-1'>
                  {[60, 120, 300].map((sec) => (
                    <Button key={sec} size='sm' variant={Number(autoCfg?.write_cooldown_sec || 120) === sec ? 'default' : 'outline'} className='h-6 px-2 text-[11px]'
                      onClick={() => updateAutoCfg({ write_cooldown_sec: sec }, `互动冷却设为 ${sec} 秒`)}>{sec} 秒</Button>
                  ))}
                </div>
              </div>
              <div className='pt-1 text-[11px] text-muted-foreground leading-relaxed'>
                当前登录态：{st?.logged_in ? <b className='text-emerald-600 dark:text-emerald-400'>{st.nickname} (Lv{st.level})</b> : <span className='text-amber-600 dark:text-amber-400'>未登录小号（只读可用）</span>}
                {' · '}今日已发：<b className='font-mono text-foreground'>{autoCfg?.write_count_today || 0}/{autoCfg?.write_daily_limit || 6}</b>
              </div>
              <div className='border-t pt-2.5 space-y-2'>
                <div className='flex items-center justify-between'>
                  <span className='font-medium text-foreground'>发评与互动记录（{actions.length}）</span>
                  {actions.length === 0 && <span className='text-[10px] text-muted-foreground'>暂无发出记录</span>}
                </div>
                {actions.length > 0 && (
                  <div className='max-h-56 overflow-y-auto space-y-2 pr-1'>
                    {actions.map((a: any) => {
                      const srcLabel = a.source === 'auto' ? '巡航自动' : (a.source === 'qq' ? 'QQ指令' : '后台手动')
                      const ok = a.ok !== false
                      return (
                        <div key={a.id} className='rounded-lg border bg-background/80 p-2 text-[11px] space-y-1'>
                          <div className='flex items-center justify-between gap-2'>
                            <div className='flex items-center gap-1.5 min-w-0'>
                              <span className={`shrink-0 rounded px-1.5 py-0.5 text-[10px] font-medium ${a.source === 'auto' ? 'bg-primary/15 text-primary' : 'bg-muted text-muted-foreground'}`}>
                                {srcLabel}
                              </span>
                              <span className={`shrink-0 rounded px-1.5 py-0.5 text-[10px] font-medium ${ok ? 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-400' : 'bg-rose-500/15 text-rose-700 dark:text-rose-400'}`}>
                                {ok ? (a.kind === 'dynamic' ? '动态已发' : '评论已发') : '发送受阻'}
                              </span>
                              <span className='font-mono text-[10px] text-muted-foreground truncate'>{a.time_str || ''}</span>
                            </div>
                            {a.url && (
                              <a href={a.url} target='_blank' rel='noreferrer' className='shrink-0 text-primary hover:underline inline-flex items-center gap-0.5 text-[10px]'>
                                直达<ExternalLink className='size-2.5' />
                              </a>
                            )}
                          </div>
                          {(a.title || a.target) && (
                            <div className='truncate text-[10px] text-muted-foreground' title={a.title || a.target}>
                              目标：{a.title ? `${a.title} (${a.target})` : a.target}
                            </div>
                          )}
                          <div className='text-foreground/95 leading-relaxed break-words'>「{a.text}」</div>
                          {!ok && a.error && (
                            <div className='text-[10px] text-rose-600 dark:text-rose-400'>原因：{a.error}</div>
                          )}
                        </div>
                      )
                    })}
                  </div>
                )}
              </div>
            </div>

            <div className='lg:col-span-7 space-y-2.5'>
              <div className='flex items-center gap-1 rounded-lg border bg-muted/40 p-0.5 w-fit text-xs'>
                <button type='button' onClick={() => setWriteTab('comment')}
                  className={`rounded-md px-3 py-1 font-medium transition ${writeTab === 'comment' ? 'bg-background shadow-sm text-foreground' : 'text-muted-foreground hover:text-foreground'}`}>
                  <MessageSquare className='mr-1 inline size-3.5' />视频发评论
                </button>
                <button type='button' onClick={() => setWriteTab('dynamic')}
                  className={`rounded-md px-3 py-1 font-medium transition ${writeTab === 'dynamic' ? 'bg-background shadow-sm text-foreground' : 'text-muted-foreground hover:text-foreground'}`}>
                  <Send className='mr-1 inline size-3.5' />发文字动态
                </button>
              </div>
              {writeTab === 'comment' ? (
                <div className='space-y-2'>
                  <Input value={cmtTarget} onChange={(e) => setCmtTarget(e.target.value)}
                    placeholder='BV 号或视频链接' className='h-8 min-w-0 text-xs' />
                  <div className='flex gap-2'>
                    <Textarea rows={2} value={cmtText} onChange={(e) => setCmtText(e.target.value)}
                      placeholder='评论正文…' className='text-xs flex-1 min-w-0' />
                    <Button size='sm' className='self-end' disabled={writing || !st?.logged_in || !autoCfg?.write_enabled} onClick={submitComment}>
                      {writing ? '发送中…' : '发送评论'}
                    </Button>
                  </div>
                </div>
              ) : (
                <div className='flex gap-2'>
                  <Textarea rows={3} value={dynText} onChange={(e) => setDynText(e.target.value)}
                    placeholder='动态内容…' className='text-xs flex-1 min-w-0' />
                  <Button size='sm' className='self-end' disabled={writing || !st?.logged_in || !autoCfg?.write_enabled} onClick={submitDynamic}>
                    {writing ? '发布中…' : '发布动态'}
                  </Button>
                </div>
              )}
            </div>
          </div>
        </CardContent>
      </Card>

      {/* 3.5 口味画像 + 追番 + 周记 */}
      <div className='grid gap-4 xl:grid-cols-3'>
        <Card>
          <CardHeader className='pb-3'>
            <CardTitle className='text-sm font-semibold'>FM 口味画像</CardTitle>
            <CardDescription className='text-xs'>
              边刷边学，已打分 {profile?.scored_count || 0} 条；高分（≥8）自动点赞收藏，今日点赞 {autoCfg?.like_count_today || 0}/{autoCfg?.like_daily_limit ?? 5}、收藏 {autoCfg?.fav_count_today || 0}/{autoCfg?.fav_daily_limit ?? 3}，不投币不关注
            </CardDescription>
          </CardHeader>
          <CardContent className='space-y-2.5'>
            <div className='flex flex-wrap gap-1.5 text-[11px]'>
              {(profile?.like_tnames || []).map((x: string) => <span key={'t' + x} className='rounded-full bg-sky-500/15 px-2 py-0.5 text-sky-600 dark:text-sky-400'>{x}</span>)}
              {(profile?.like_authors || []).map((x: string) => <span key={'a' + x} className='rounded-full bg-violet-500/15 px-2 py-0.5 text-violet-600 dark:text-violet-400'>@{x}</span>)}
              {(profile?.dislike_keywords || []).map((x: string) => <span key={'d' + x} className='rounded-full bg-zinc-500/15 px-2 py-0.5 text-muted-foreground line-through'>{x}</span>)}
              {!profile?.like_tnames?.length && !profile?.like_authors?.length && <span className='text-muted-foreground'>画像还在攒，刷几轮就有了</span>}
            </div>
            <Textarea value={profileSummary} onChange={(e) => setProfileSummary(e.target.value)} rows={2} className='text-xs' placeholder='口味总结（可手改）' />
            <Input value={profileKw} onChange={(e) => setProfileKw(e.target.value)} className='h-8 text-xs' placeholder='喜欢的关键词，用、分隔' />
            <Button size='sm' disabled={extraBusy === 'profile'} onClick={saveProfile}>
              <Save className='mr-1.5 size-3.5' />保存画像
            </Button>
          </CardContent>
        </Card>

        <Card>
          <CardHeader className='pb-3'>
            <CardTitle className='text-sm font-semibold'>追番与番剧记忆</CardTitle>
            <CardDescription className='text-xs'>评分达 {autoCfg?.bangumi_threshold ?? 8} 分自动追；看一集写一篇观后感存记忆（拿不到字幕会如实标注降级）</CardDescription>
          </CardHeader>
          <CardContent className='space-y-2.5'>
            <div className='flex gap-2'>
              <Input value={bangumiKw} onChange={(e) => setBangumiKw(e.target.value)} className='h-8 min-w-0 flex-1 text-xs' placeholder='搜番名，如 葬送的芙莉莲'
                onKeyDown={(e) => { if (e.key === 'Enter') searchBangumi() }} />
              <Button size='sm' variant='outline' disabled={extraBusy === 'bgsearch'} onClick={searchBangumi}>
                <Search className='mr-1 size-3.5' />搜番
              </Button>
              <Button size='sm' variant='outline' disabled={extraBusy === 'bgcheck'} onClick={checkBangumi}>查更新</Button>
              <Button size='sm' variant='ghost' disabled={extraBusy === 'timeline'} onClick={loadTimeline}>时间线</Button>
            </div>
            {bangumiResults.length > 0 && (
              <div className='space-y-1.5'>
                {bangumiResults.slice(0, 4).map((r: any) => (
                  <div key={r.season_id} className='flex items-center justify-between gap-2 rounded-lg border px-2.5 py-1.5 text-xs'>
                    <span className='min-w-0 truncate'>{r.title} <span className='text-muted-foreground'>{r.score ? `${r.score}分` : ''} {r.styles}</span></span>
                    <Button size='sm' variant={r.followed ? 'ghost' : 'outline'} className='h-6 shrink-0 text-[11px]' disabled={r.followed || extraBusy === 'bgadd' + r.season_id} onClick={() => addBangumi(r.season_id)}>
                      {r.followed ? '在追了' : '追番'}
                    </Button>
                  </div>
                ))}
              </div>
            )}
            {timeline.length > 0 && (
              <div className='max-h-28 space-y-1 overflow-y-auto text-[11px] text-muted-foreground'>
                {timeline.filter((d: any) => d.episodes?.length).slice(0, 4).map((d: any) => (
                  <div key={d.date}><span className='font-medium text-foreground'>{d.date}{d.is_today ? ' 今天' : ''}</span>：{d.episodes.slice(0, 4).map((e: any) => e.title).join('、')}</div>
                ))}
              </div>
            )}
            {bangumi.length === 0 ? (
              <p className='text-xs text-muted-foreground'>还没追的番，搜一部加上，或者等画像关键词触发自动追番。</p>
            ) : bangumi.map((item: any) => (
              <div key={item.season_id} className='rounded-lg border px-2.5 py-2 text-xs space-y-1'>
                <div className='flex items-center justify-between gap-2'>
                  <span className='min-w-0 truncate font-medium'>《{item.title}》<span className='ml-1 font-normal text-muted-foreground'>{item.rating ? `${item.rating}分` : ''} · {item.latest_desc || `共${item.total_eps}话`} · 已看 {(item.watched_ep_ids || []).length} 话</span></span>
                  <Button size='sm' className='h-6 shrink-0 text-[11px]' disabled={extraBusy === 'bgwatch' + item.season_id} onClick={() => watchBangumi(item.season_id)}>
                    <Play className='mr-1 size-3' />看下一集
                  </Button>
                </div>
                {item.update_notice && <p className='text-amber-600 dark:text-amber-400'>{item.update_notice}</p>}
                {(item.memory || []).slice(0, 2).map((mem: any) => (
                  <details key={mem.ep_id + mem.ts} className='rounded bg-muted/50 px-2 py-1.5'>
                    <summary className='cursor-pointer list-none text-[11px]'>
                      <span className='font-medium'>第{mem.ep_title}话 {mem.long_title}</span>
                      <span className='ml-1 text-muted-foreground'>{mem.time_str} · {mem.based_on}</span>
                    </summary>
                    <p className='pt-1 leading-relaxed text-foreground/90'>{mem.review}</p>
                  </details>
                ))}
              </div>
            ))}
          </CardContent>
        </Card>

        {foldWrap('weekly', weekly.length === 0 && !sharePreview?.share_text, 'B站周记与好片分享', '每周日晚自动写周记，还没有周记', (
        <Card>
          <CardHeader className='pb-3'>
            <CardTitle className='text-sm font-semibold'>B站周记与好片分享</CardTitle>
            <CardDescription className='text-xs'>
              每周日晚 {autoCfg?.weekly_hour ?? 21}:00 自动写周记；自动分享{sharePreview?.auto_share_enabled ? '已开启' : '未开启'}{sharePreview?.auto_share_group_id ? `（群 ${sharePreview.auto_share_group_id}）` : '（还没选群，只预览不发送）'}
            </CardDescription>
          </CardHeader>
          <CardContent className='space-y-2.5'>
            <div className='flex flex-wrap gap-2'>
              <Button size='sm' disabled={extraBusy === 'weekly'} onClick={genWeekly}>
                <Sparkles className='mr-1.5 size-3.5' />立即生成周记
              </Button>
              {sharePreview?.share_text && (
                <Button size='sm' variant='outline' onClick={() => copyText(sharePreview.share_text).then(() => toast.success('分享文案已复制'))}>
                  复制好片分享文案
                </Button>
              )}
            </div>
            {weekly.length === 0 ? (
              <p className='text-xs text-muted-foreground'>还没有周记，点上方按钮生成第一篇。</p>
            ) : weekly.slice(0, 3).map((w: any, i: number) => (
              <details key={w.id} open={i === 0} className='rounded-lg border px-2.5 py-2 text-xs'>
                <summary className='cursor-pointer list-none font-medium'>
                  {w.title} <span className='font-normal text-muted-foreground'>{w.time_str} · 本周 {w.record_count} 条</span>
                </summary>
                <p className='whitespace-pre-wrap pt-1.5 leading-relaxed text-foreground/90'>{w.content}</p>
              </details>
            ))}
            {sharePreview?.share_text && (
              <div className='rounded-lg bg-muted/50 px-2.5 py-2 text-[11px] leading-relaxed'>
                <div className='mb-0.5 font-medium text-muted-foreground'>好片分享预览（{sharePreview.would_send ? '巡航时会自动发' : 'dry-run，未发送'}）</div>
                <p className='whitespace-pre-wrap'>{sharePreview.share_text}</p>
              </div>
            )}
          </CardContent>
        </Card>
        ))}
      </div>


      {/* 3.5 B站私信回复 */}
      {foldWrap('dm', !!dm && !dm.records?.length, 'FM B站私信回复', dm?.enabled ? '已开启，还没有私信记录' : '已关闭', (
      <Card>
        <CardHeader className='pb-3'>
          <CardTitle className='flex flex-wrap items-center gap-2 text-sm font-semibold'>
            <MessageSquare className='size-4' />FM B站私信回复
            <span className={`rounded-full px-2 py-0.5 text-[11px] font-normal ${dm?.enabled ? 'bg-emerald-500/15 text-emerald-600 dark:text-emerald-400' : 'bg-muted text-muted-foreground'}`}>
              {!dm ? '加载中' : dm.enabled ? '开启' : '已关闭'}
            </span>
          </CardTitle>
          <CardDescription className='text-xs'>
            每 30 秒看一遍私信，新消息延迟 20–90 秒按 FM 人设回复；广告链接不回，今日已回 {dm?.today_total ?? 0}/{dm?.daily_limit ?? 20}，每人每天最多 {dm?.per_user_daily ?? 5} 条。
            {dm?.pending ? ` 待回复 ${dm.pending} 条。` : ''}
            {dm?.last_error ? ` 上次检查失败：${dm.last_error}` : ''}
          </CardDescription>
        </CardHeader>
        <CardContent className='space-y-2.5'>
          <div className='flex flex-wrap items-center gap-2 text-xs'>
            <Button size='sm' variant='outline' disabled={extraBusy === 'dmcfg'} onClick={toggleDm}>
              {dm?.enabled ? '关闭私信回复' : '开启私信回复'}
            </Button>
            <Button size='sm' variant='outline' disabled={extraBusy === 'dmpoll'} onClick={pollDm}>
              立即检查私信
            </Button>
          </div>
          {!dm?.records?.length ? (
            <p className='text-xs text-muted-foreground'>还没有私信记录。给 FM 的 B 站小号发一条私信试试。</p>
          ) : dm.records.slice(0, 10).map((r: any, i: number) => (
            <div key={i} className='rounded-lg border px-2.5 py-2 text-xs'>
              <span className='font-medium'>{r.name || '网友'}</span>
              <span className='ml-1 text-muted-foreground'>{r.time_str} · {{ replied: '已回复', queued: '待回复', skipped_ad: '广告不回', skipped_limit: '限额跳过', failed: '发送失败', uncertain: '结果不确定', baseline: '基线' }[r.kind as string] || r.kind}</span>
              {r.text ? <p className='pt-1 text-foreground/90'>对方：{r.text}</p> : null}
              {r.reply ? <p className='pt-0.5 text-foreground/90'>FM：{r.reply}</p> : null}
              {r.detail ? <p className='pt-0.5 text-muted-foreground'>{r.detail}</p> : null}
            </div>
          ))}
        </CardContent>
      </Card>
      ))}


      {/* 3.55 说说同步B站动态 */}
      {foldWrap('dyn', !!dynSync && !dynSync.records?.length, '说说同步 B站动态', dynSync?.enabled ? '已开启，还没有同步记录' : '已关闭', (
      <Card>
        <CardHeader className='pb-3'>
          <CardTitle className='flex flex-wrap items-center gap-2 text-sm font-semibold'>
            <MessageSquare className='size-4' />说说同步 B站动态
            <span className={`rounded-full px-2 py-0.5 text-[11px] font-normal ${dynSync?.enabled ? 'bg-emerald-500/15 text-emerald-600 dark:text-emerald-400' : 'bg-muted text-muted-foreground'}`}>
              {!dynSync ? '加载中' : dynSync.enabled ? '开启' : '已关闭'}
            </span>
          </CardTitle>
          <CardDescription className='text-xs'>
            QQ空间说说发成功后延迟 3–10 分钟同步同一内容到 B站动态（带配图），每天最多 {dynSync?.daily_limit ?? 4} 条，今日已同步 {dynSync?.today_total ?? 0} 条，存量不补发。
            {dynSync?.pending ? ` 待同步 ${dynSync.pending} 条。` : ''}
            {dynSync?.last_error ? ` 上次检查失败：${dynSync.last_error}` : ''}
          </CardDescription>
        </CardHeader>
        <CardContent className='space-y-2.5'>
          <div className='flex flex-wrap items-center gap-2 text-xs'>
            <Button size='sm' variant='outline' disabled={extraBusy === 'dyncfg'} onClick={() => toggleSocial('dyn')}>
              {dynSync?.enabled ? '关闭同步' : '开启同步'}
            </Button>
            <Button size='sm' variant='outline' disabled={extraBusy === 'dynpoll'} onClick={() => pollSocial('dyn')}>
              立即检查说说
            </Button>
          </div>
          {!dynSync?.records?.length ? (
            <p className='text-xs text-muted-foreground'>还没有同步记录。下一条说说发出后会自动同步过来。</p>
          ) : dynSync.records.slice(0, 10).map((r: any, i: number) => (
            <div key={i} className='rounded-lg border px-2.5 py-2 text-xs'>
              <span className='text-muted-foreground'>{r.time_str} · {{ synced: '已同步', queued: '待同步', skipped_private: '非公开跳过', skipped_stale: '太旧跳过', skipped_limit: '限额跳过', failed: '同步失败', uncertain: '结果不确定', baseline: '基线' }[r.kind as string] || r.kind}</span>
              {r.text ? <p className='pt-1 text-foreground/90'>{r.text}</p> : null}
              {r.detail ? <p className='pt-0.5 text-muted-foreground'>{r.detail}</p> : null}
              {r.url ? <a className='pt-0.5 block text-primary' href={r.url} target='_blank' rel='noreferrer'>{r.url}</a> : null}
            </div>
          ))}
        </CardContent>
      </Card>
      ))}

      {/* 3.56 B站评论区回复 */}
      {foldWrap('cmt', !!cmt && !cmt.records?.length, 'FM B站评论区回复', cmt?.enabled ? '已开启，还没有评论回复记录' : '已关闭', (
      <Card>
        <CardHeader className='pb-3'>
          <CardTitle className='flex flex-wrap items-center gap-2 text-sm font-semibold'>
            <MessageSquare className='size-4' />FM B站评论区回复
            <span className={`rounded-full px-2 py-0.5 text-[11px] font-normal ${cmt?.enabled ? 'bg-emerald-500/15 text-emerald-600 dark:text-emerald-400' : 'bg-muted text-muted-foreground'}`}>
              {!cmt ? '加载中' : cmt.enabled ? '开启' : '已关闭'}
            </span>
          </CardTitle>
          <CardDescription className='text-xs'>
            有人楼中楼回复 FM 的评论或 @FM 时，延迟 1–5 分钟按人设接话；广告链接不回，今日已回 {cmt?.today_total ?? 0}/{cmt?.daily_limit ?? 10}，每人每天最多 {cmt?.per_user_daily ?? 3} 条，夜间静默。
            {cmt?.pending ? ` 待回复 ${cmt.pending} 条。` : ''}
            {cmt?.last_error ? ` 上次检查失败：${cmt.last_error}` : ''}
          </CardDescription>
        </CardHeader>
        <CardContent className='space-y-2.5'>
          <div className='flex flex-wrap items-center gap-2 text-xs'>
            <Button size='sm' variant='outline' disabled={extraBusy === 'cmtcfg'} onClick={() => toggleSocial('cmt')}>
              {cmt?.enabled ? '关闭评论回复' : '开启评论回复'}
            </Button>
            <Button size='sm' variant='outline' disabled={extraBusy === 'cmtpoll'} onClick={() => pollSocial('cmt')}>
              立即检查提醒
            </Button>
          </div>
          {!cmt?.records?.length ? (
            <p className='text-xs text-muted-foreground'>还没有评论回复记录。有人回复或 @ 她时会出现在这里。</p>
          ) : cmt.records.slice(0, 10).map((r: any, i: number) => (
            <div key={i} className='rounded-lg border px-2.5 py-2 text-xs'>
              <span className='font-medium'>{r.name || '网友'}</span>
              <span className='ml-1 text-muted-foreground'>{r.time_str} · {{ replied: '已回复', queued: '待回复', skipped_ad: '广告不回', skipped_empty: '只有@不回', skipped_biz: '非评论跳过', skipped_limit: '限额跳过', failed: '发送失败', uncertain: '结果不确定', baseline: '基线' }[r.kind as string] || r.kind}</span>
              {r.text ? <p className='pt-1 text-foreground/90'>对方：{r.text}</p> : null}
              {r.reply ? <p className='pt-0.5 text-foreground/90'>FM：{r.reply}</p> : null}
              {r.detail ? <p className='pt-0.5 text-muted-foreground'>{r.detail}</p> : null}
            </div>
          ))}
        </CardContent>
      </Card>
      ))}

      {/* 3.6 做梦日记 */}
      {foldWrap('dream', !!dream && !dream.items?.length, 'FM 做梦日记', dream?.enabled ? '已开启，还没有梦' : '已关闭', (
      <Card>
        <CardHeader className='pb-3'>
          <CardTitle className='flex flex-wrap items-center gap-2 text-sm font-semibold'>
            <Moon className='size-4' />FM 做梦日记
            <span className={`rounded-full px-2 py-0.5 text-[11px] font-normal ${dream?.sleeping ? 'bg-indigo-500/15 text-indigo-600 dark:text-indigo-400' : 'bg-amber-500/15 text-amber-600 dark:text-amber-400'}`}>
              {!dream ? '加载中' : !dream.enabled ? '已关闭' : dream.sleeping ? '睡着了' : '醒着'}
            </span>
          </CardTitle>
          <CardDescription className='text-xs'>
            每晚 {dream?.config?.sleep_start || '23:30'}–{dream?.config?.sleep_end || '07:30'} 睡觉做梦，醒来写日记；睡觉只是拟人状态，FM 照常回消息。群里喊「fm 昨晚梦到什么」能听简版，你私聊问是完整版。
            {dream?.latest ? ` 昨晚的梦：《${dream.latest.title}》` : ' 还没有梦。'}
            {dream?.meta?.last_error ? ` 上次生成失败：${dream.meta.last_error}（会自动重试）` : ''}
          </CardDescription>
        </CardHeader>
        <CardContent className='space-y-2.5'>
          <div className='flex flex-wrap items-center gap-2 text-xs'>
            <Button size='sm' disabled={extraBusy === 'dream'} onClick={genDream}>
              <Sparkles className='mr-1.5 size-3.5' />立即做梦/生成
            </Button>
            <Button size='sm' variant='outline' disabled={extraBusy === 'dreamcfg'}
              onClick={() => saveDreamCfg({ enabled: !dream?.enabled })}>
              {dream?.enabled ? '关闭做梦' : '开启做梦'}
            </Button>
            <span className='flex items-center gap-1.5'>
              <Input type='time' value={dreamStart} onChange={(e) => setDreamStart(e.target.value)} className='h-8 w-28 text-xs' />
              <span className='text-muted-foreground'>睡</span>
              <Input type='time' value={dreamEnd} onChange={(e) => setDreamEnd(e.target.value)} className='h-8 w-28 text-xs' />
              <span className='text-muted-foreground'>醒</span>
              <Button size='sm' variant='outline' disabled={extraBusy === 'dreamcfg'}
                onClick={() => saveDreamCfg({ sleep_start: dreamStart, sleep_end: dreamEnd })}>
                <Save className='mr-1 size-3.5' />保存时段
              </Button>
            </span>
          </div>
          {!dream?.items?.length ? (
            <p className='text-xs text-muted-foreground'>还没有梦，点「立即做梦/生成」补一篇，或者等今晚睡醒自动生成。</p>
          ) : dream.items.slice(0, 7).map((d: any, i: number) => (
            <details key={d.date} open={i === 0} className='rounded-lg border px-2.5 py-2 text-xs'>
              <summary className='cursor-pointer list-none font-medium'>
                {d.date}《{d.title}》
                <span className='ml-1 font-normal text-muted-foreground'>{d.sleep_date} 夜 · {d.time_str}{(d.materials || []).length ? ` · 素材：${d.materials.join('、')}` : ''}</span>
              </summary>
              <p className='whitespace-pre-wrap pt-1.5 leading-relaxed text-foreground/90'>🌙 {d.dream}</p>
              <p className='whitespace-pre-wrap pt-1.5 leading-relaxed text-foreground/90'>📔 {d.diary}</p>
            </details>
          ))}
        </CardContent>
      </Card>
      ))}

      {/* 4. FM B站观看手账 */}
      <Card>
        <CardHeader className='flex flex-row flex-wrap items-center justify-between gap-3 pb-3'>
          <div>
            <CardTitle className='text-sm font-semibold'>FM B站观看手账（{filteredRecords.length}）</CardTitle>
            <CardDescription className='text-xs'>自主巡航、QQ 群链接解析与手动搜索看过的 B 站视频封面、热评弹幕及 FM 观后感</CardDescription>
          </div>
          <div className='flex flex-wrap items-center gap-2'>
            <div className='flex items-center rounded-lg border bg-muted/40 p-0.5 text-xs'>
              {([['all', '全部'], ['auto', '自主巡航'], ['qq', 'QQ 唤起'], ['manual', '手动']] as const).map(([k, lbl]) => (
                <button key={k} type='button' onClick={() => setSrcFilter(k)}
                  className={`rounded-md px-2.5 py-1 text-[11px] font-medium transition ${srcFilter === k ? 'bg-background shadow-sm text-foreground' : 'text-muted-foreground hover:text-foreground'}`}>
                  {lbl}
                </button>
              ))}
            </div>
            <Input value={kwFilter} onChange={(e) => setKwFilter(e.target.value)} placeholder='筛选 UP / 标题…' className='h-7 w-full min-w-0 text-xs sm:w-44' />
            <select value={scoreFilter} onChange={(e) => setScoreFilter(e.target.value)} className='h-7 rounded-md border bg-background px-1.5 text-[11px]'>
              <option value='all'>全部分数</option>
              <option value='high'>≥8 高分</option>
              <option value='mid'>6–8 分</option>
              <option value='low'>{'<6'} 分</option>
              <option value='unscored'>未打分</option>
            </select>
            <select value={moodFilter} onChange={(e) => setMoodFilter(e.target.value)} className='h-7 rounded-md border bg-background px-1.5 text-[11px]'>
              <option value='all'>全部心情</option>
              {moodOptions.map((m: string) => <option key={m} value={m}>{m}</option>)}
            </select>
            <select value={pickFilter} onChange={(e) => setPickFilter(e.target.value)} className='h-7 rounded-md border bg-background px-1.5 text-[11px]'>
              <option value='all'>全部来源</option>
              <option value='热门'>热门</option>
              <option value='画像搜索'>画像搜索</option>
              <option value='关注更新'>关注更新</option>
            </select>
            {records.length > 0 && (
              <Button size='sm' variant='ghost' className='h-7 text-xs text-muted-foreground hover:text-destructive' onClick={clearHistory}>
                <Trash2 className='mr-1 size-3.5' />清空
              </Button>
            )}
          </div>
        </CardHeader>
        <CardContent>
          {filteredRecords.length > 0 ? (
            <div className='grid gap-4 sm:grid-cols-2 xl:grid-cols-3'>
              {filteredRecords.map((rec: any) => {
                const sb = srcBadge(rec.source)
                const coverSrc = rec.cover_url || ''
                const stat = rec.stat || {}
                return (
                  <div key={rec.id} className='group flex flex-col overflow-hidden rounded-xl border bg-card transition hover:shadow-md'>
                    <div className='relative aspect-video w-full overflow-hidden bg-muted'>
                      {coverSrc ? (
                        <img src={coverSrc} alt={rec.title || 'B站封面'} loading='lazy'
                          onClick={() => setZoomSrc(coverSrc)}
                          className='size-full object-cover cursor-zoom-in transition duration-300 group-hover:scale-[1.02]' />
                      ) : (
                        <div className='flex size-full items-center justify-center text-xs text-muted-foreground'>暂无封面</div>
                      )}
                      <span className={`absolute left-2.5 top-2.5 rounded-md px-2 py-0.5 text-[10px] font-medium shadow-sm ${sb.cls}`}>
                        {sb.label}{rec.query ? ` · ${rec.query}` : ''}
                      </span>
                      {rec.score != null && (
                        <span className='absolute right-2.5 top-2.5 rounded-md bg-rose-600/95 px-1.5 py-0.5 text-[11px] font-bold text-white shadow-sm'>
                          {Number(rec.score).toFixed(1)}分{rec.mood ? ` · ${rec.mood}` : ''}
                        </span>
                      )}
                      {rec.has_subtitle && rec.score == null && (
                        <span className='absolute right-2.5 top-2.5 rounded-md bg-emerald-600/90 px-1.5 py-0.5 text-[10px] font-medium text-white'>含字幕</span>
                      )}
                      <span className='absolute bottom-2 left-2.5 rounded bg-black/65 px-1.5 py-0.5 font-mono text-[10px] text-white'>
                        {rec.time_str || ''} · {fmtCount(stat.view)}播放
                      </span>
                      {coverSrc && (
                        <button type='button' onClick={() => setZoomSrc(coverSrc)}
                          className='absolute bottom-2 right-2 rounded bg-black/65 p-1 text-white opacity-0 transition group-hover:opacity-100' title='放大封面'>
                          <Maximize2 className='size-3.5' />
                        </button>
                      )}
                    </div>
                    <div className='flex flex-1 flex-col justify-between gap-2.5 p-3'>
                      <div className='space-y-1.5'>
                        <div className='flex items-center justify-between gap-2'>
                          <span className='truncate text-xs font-semibold text-foreground'>
                            @{rec.author || 'UP主'}
                            {rec.tname && <span className='ml-1.5 rounded bg-muted px-1 py-0.5 text-[10px] font-normal text-muted-foreground'>{rec.tname}</span>}
                          </span>
                          <div className='flex shrink-0 items-center gap-1'>
                            <a href={rec.url} target='_blank' rel='noreferrer' title='去 B 站观看'
                              className='rounded p-1 text-muted-foreground hover:bg-muted hover:text-foreground'>
                              <ExternalLink className='size-3.5' />
                            </a>
                            <button type='button' onClick={() => { setCmtTarget(rec.bvid || rec.url); setWriteTab('comment'); toast.info(`已填入目标 ${rec.bvid}，请到上方互动区填写评论`) }}
                              title='去该视频写评论' className='rounded p-1 text-muted-foreground hover:bg-muted hover:text-foreground'>
                              <MessageSquare className='size-3.5' />
                            </button>
                            {groups.length > 0 && (
                              <button type='button' onClick={() => setShareTarget(rec)} title='分享到 QQ 群'
                                className='rounded p-1 text-muted-foreground hover:bg-muted hover:text-foreground'>
                                <Send className='size-3.5' />
                              </button>
                            )}
                            <button type='button' onClick={() => deleteRecord(rec.id)} title='删除记录'
                              className='rounded p-1 text-muted-foreground hover:bg-destructive/10 hover:text-destructive'>
                              <Trash2 className='size-3.5' />
                            </button>
                          </div>
                        </div>
                        <p className='line-clamp-2 text-xs text-muted-foreground leading-relaxed' title={rec.title}>{rec.title}</p>
                        {Array.isArray(rec.comments) && rec.comments.length > 0 && (
                          <p className='line-clamp-1 text-[10px] text-muted-foreground/80' title={rec.comments.join(' | ')}>
                            热评：{rec.comments[0]}
                          </p>
                        )}
                      </div>
                      {rec.comment && (
                        <details className='group/comment rounded-lg bg-muted/50 px-2.5 py-2 text-[11px] leading-relaxed text-foreground/90'>
                          <summary className='cursor-pointer list-none'>
                            <span className='mr-1 inline-flex items-center gap-1 font-semibold text-primary'>
                              <Sparkles className='size-3' />FM 观后感
                            </span>
                            <span className='line-clamp-1 text-muted-foreground group-open/comment:hidden'>{rec.comment}</span>
                            <span className='text-[10px] text-primary group-open/comment:hidden'>展开</span>
                          </summary>
                          <div className='pt-1'>{rec.comment}</div>
                        </details>
                      )}
                      {(() => {
                        const matched = !rec.posted_reply ? actions.find((a: any) => a.kind === 'comment' && a.ok !== false && a.target === rec.bvid) : null
                        const replyTxt = rec.posted_reply || matched?.text
                        const replyUrl = rec.posted_reply_url || matched?.url || rec.url
                        const replyTime = rec.posted_reply_time || matched?.time_str || ''
                        const replySrc = (rec.posted_reply_source || matched?.source) === 'auto' ? '巡航自动' : ((rec.posted_reply_source || matched?.source) === 'qq' ? 'QQ指令' : '小号发出')
                        if (!replyTxt) return null
                        return (
                          <div className='rounded-lg border border-emerald-500/30 bg-emerald-500/10 px-2.5 py-1.5 text-[11px] leading-relaxed text-emerald-900 dark:text-emerald-200'>
                            <div className='flex items-center justify-between gap-2 mb-0.5'>
                              <span className='inline-flex items-center gap-1 font-semibold text-emerald-700 dark:text-emerald-400 text-[10px]'>
                                <MessageSquare className='size-3' />已发评论 · {replySrc}{replyTime ? ` (${replyTime})` : ''}
                              </span>
                              <a href={replyUrl} target='_blank' rel='noreferrer' className='inline-flex items-center gap-0.5 text-[10px] text-emerald-700 dark:text-emerald-300 hover:underline'>
                                去评论区<ExternalLink className='size-2.5' />
                              </a>
                            </div>
                            <div className='break-words'>{replyTxt}</div>
                          </div>
                        )
                      })()}
                    </div>
                  </div>
                )
              })}
            </div>
          ) : (
            <Empty>
              {records.length === 0
                ? '暂无 B 站观看记录，点「立即刷一轮」或「刷热门 2 条」立刻开始收录。'
                : '当前筛选条件下没有匹配的 B 站视频记录。'}
            </Empty>
          )}
        </CardContent>
      </Card>

      {zoomSrc && (
        <div className='fixed inset-0 z-50 flex items-center justify-center bg-black/80 p-4' onClick={() => setZoomSrc('')}>
          <div className='relative max-w-4xl w-full rounded-2xl bg-black/40 p-2 shadow-2xl' onClick={(e) => e.stopPropagation()}>
            <button type='button' onClick={() => setZoomSrc('')} className='absolute right-4 top-4 rounded-full bg-black/75 p-1.5 text-white hover:bg-black'>
              <X className='size-4' />
            </button>
            <img src={zoomSrc} alt='高清封面' className='w-full h-auto rounded-xl' />
          </div>
        </div>
      )}

      {shareTarget && (
        <div className='fixed inset-0 z-50 flex items-center justify-center bg-black/60 p-4' onClick={() => setShareTarget(null)}>
          <div className='w-full max-w-md rounded-2xl border bg-background p-4 shadow-xl space-y-3' onClick={(e) => e.stopPropagation()}>
            <div className='flex items-center justify-between'>
              <h3 className='text-sm font-semibold'>分享 B 站视频感想给 QQ 群</h3>
              <button type='button' onClick={() => setShareTarget(null)} className='rounded p-1 hover:bg-muted'><X className='size-4' /></button>
            </div>
            <div className='rounded-lg border bg-muted/30 p-2.5 text-xs space-y-1'>
              <div className='font-semibold'>@{shareTarget.author}</div>
              <p className='line-clamp-2 text-muted-foreground'>{shareTarget.title}</p>
              {shareTarget.comment && <p className='text-primary pt-1'>FM：{shareTarget.comment}</p>}
            </div>
            <div className='space-y-1.5'>
              <label className='text-xs text-muted-foreground'>选择目标 QQ 群</label>
              <select value={shareGid} onChange={(e) => setShareGid(e.target.value)}
                className='h-9 w-full rounded-md border bg-background px-2.5 text-xs'>
                {groups.map((g: any) => {
                  const gid = String(g.group_id || g.id || '')
                  return <option key={gid} value={gid}>{g.name || g.group_name || `群聊 ${gid}`}（{gid}）</option>
                })}
              </select>
            </div>
            <div className='flex justify-end gap-2 pt-1'>
              <Button variant='outline' size='sm' onClick={() => setShareTarget(null)}>取消</Button>
              <Button size='sm' disabled={sharing || !shareGid} onClick={shareToQQ}>
                {sharing ? '发送中…' : '立即发群'}
              </Button>
            </div>
          </div>
        </div>
      )}
    </div>
  )
}

/* ── 19. 世界足迹（OpenStreetMap / 真实路网漫步） ── */
function outOfChina(lat: number, lon: number) {
  if (!(lon >= 73.5 && lon <= 135.08 && lat >= 18.0 && lat <= 53.6)) return true
  if (lon > 124.5 && lat < 40.0) return true
  return false
}
function gcjTransformLat(x: number, y: number) {
  let ret = -100.0 + 2.0 * x + 3.0 * y + 0.2 * y * y + 0.1 * x * y + 0.2 * Math.sqrt(Math.abs(x))
  ret += ((20.0 * Math.sin(6.0 * x * Math.PI) + 20.0 * Math.sin(2.0 * x * Math.PI)) * 2.0) / 3.0
  ret += ((20.0 * Math.sin(y * Math.PI) + 40.0 * Math.sin((y / 3.0) * Math.PI)) * 2.0) / 3.0
  ret += ((160.0 * Math.sin((y / 12.0) * Math.PI) + 320 * Math.sin((y * Math.PI) / 30.0)) * 2.0) / 3.0
  return ret
}
function gcjTransformLon(x: number, y: number) {
  let ret = 300.0 + x + 2.0 * y + 0.1 * x * x + 0.1 * x * y + 0.1 * Math.sqrt(Math.abs(x))
  ret += ((20.0 * Math.sin(6.0 * x * Math.PI) + 20.0 * Math.sin(2.0 * x * Math.PI)) * 2.0) / 3.0
  ret += ((20.0 * Math.sin(x * Math.PI) + 40.0 * Math.sin((x / 3.0) * Math.PI)) * 2.0) / 3.0
  ret += ((150.0 * Math.sin((x / 12.0) * Math.PI) + 300.0 * Math.sin((x / 30.0) * Math.PI)) * 2.0) / 3.0
  return ret
}
function wgs84ToGcj02(lat: number, lon: number) {
  if (outOfChina(lat, lon)) return { lat, lon }
  const a = 6378245.0
  const ee = 0.00669342162296594323
  let dLat = gcjTransformLat(lon - 105.0, lat - 35.0)
  let dLon = gcjTransformLon(lon - 105.0, lat - 35.0)
  const radLat = (lat / 180.0) * Math.PI
  let magic = Math.sin(radLat)
  magic = 1 - ee * magic * magic
  const sqrtMagic = Math.sqrt(magic)
  dLat = (dLat * 180.0) / (((a * (1 - ee)) / (magic * sqrtMagic)) * Math.PI)
  dLon = (dLon * 180.0) / ((a / sqrtMagic) * Math.cos(radLat) * Math.PI)
  return { lat: lat + dLat, lon: lon + dLon }
}
function gcj02ToWgs84(lat: number, lon: number) {
  if (outOfChina(lat, lon)) return { lat, lon }
  const g = wgs84ToGcj02(lat, lon)
  return { lat: Number((lat * 2 - g.lat).toFixed(6)), lon: Number((lon * 2 - g.lon).toFixed(6)) }
}

function llToWorldPx(lat: number, lon: number, zoom: number) {
  const clampLat = Math.max(-85.05, Math.min(85.05, lat))
  const scale = 256 * Math.pow(2, zoom)
  const x = ((lon + 180) / 360) * scale
  const rad = (clampLat * Math.PI) / 180
  const y = ((1 - Math.log(Math.tan(rad) + 1 / Math.cos(rad)) / Math.PI) / 2) * scale
  return { x, y }
}

function worldPxToLl(x: number, y: number, zoom: number) {
  const scale = 256 * Math.pow(2, zoom)
  const lon = (x / scale) * 360 - 180
  const n = Math.PI - (2 * Math.PI * y) / scale
  const lat = (180 / Math.PI) * Math.atan(0.5 * (Math.exp(n) - Math.exp(-n)))
  return { lat: Number(lat.toFixed(6)), lon: Number(lon.toFixed(6)) }
}

export function WorldPage() {
  const [st, setSt] = useState<any>({})
  const [cfg, setCfg] = useState<any>({ enabled: true, mode: 'walk', tile_style: 'osm' })
  const [presets, setPresets] = useState<any[]>([])
  const [diary, setDiary] = useState<any[]>([])
  const [destInput, setDestInput] = useState('')
  const [candidates, setCandidates] = useState<any[]>([])
  const [busy, setBusy] = useState(false)
  const [zoom, setZoom] = useState(15)
  const [followFm, setFollowFm] = useState(true)
  const [viewCenter, setViewCenter] = useState<{ lat: number; lon: number }>({ lat: 25.048, lon: 102.703 })
  const [picked, setPicked] = useState<{ lat: number; lon: number } | null>(null)
  const [mapSize, setMapSize] = useState({ w: 720, h: 460 })
  const mapRef = useRef<HTMLDivElement>(null)
  const dragRef = useRef<{ active: boolean; sx: number; sy: number; cx: number; cy: number; moved: boolean }>({
    active: false, sx: 0, sy: 0, cx: 0, cy: 0, moved: false,
  })

  const [loadErr, setLoadErr] = useState('')
  const loadAll = useCallback(async () => {
    try {
      const [s, d]: any[] = await Promise.all([
        fmGet('/api/v2/world/state'),
        fmGet('/api/v2/world/diary?limit=30'),
      ])
      if (s?.ok === false) throw new Error(s.error || '世界状态读取失败')
      if (s?.state) {
        setSt(s.state)
        setPresets(s.presets || [])
        if (s.config) setCfg(s.config)
      }
      if (d?.records) setDiary(d.records)
      setLoadErr('')
    } catch (e: any) { setLoadErr(e.message) }
  }, [])

  useEffect(() => {
    loadAll()
    const tm = setInterval(() => { if (document.visibilityState === 'visible') loadAll() }, 15000)
    return () => clearInterval(tm)
  }, [loadAll])

  useEffect(() => {
    if (followFm && st?.lat && st?.lon) {
      setViewCenter({ lat: Number(st.lat), lon: Number(st.lon) })
    }
  }, [followFm, st?.lat, st?.lon])

  useEffect(() => {
    const el = mapRef.current
    if (!el) return
    const sync = () => setMapSize({ w: el.clientWidth || 720, h: el.clientHeight || 460 })
    sync()
    window.addEventListener('resize', sync)
    return () => window.removeEventListener('resize', sync)
  }, [])

  const saveCfg = async (patch: Record<string, any>, tip?: string) => {
    try {
      const r: any = await fmPost('/api/v2/world/config', patch, 12000)
      if (r?.ok === false) throw new Error(r.error || '保存失败')
      if (r?.config) setCfg(r.config)
      if (tip) toast.success(tip)
    } catch (e: any) {
      toast.error(e.message)
    }
  }

  const [foodBusy, setFoodBusy] = useState(false)
  const shareFoodNow = async (dryRun?: boolean) => {
    setFoodBusy(true)
    try {
      const r: any = await fmPost('/api/v2/world/share_food', { dry_run: !!dryRun }, 115000)
      if (!r?.ok) throw new Error(r?.error || '分享失败')
      toast.success((dryRun ? '美食预览已生成：' : '已吃好并分享美食：') + (r.food_name || '成功'))
      loadAll()
    } catch (e: any) {
      toast.error('美食分享失败：' + e.message)
    } finally {
      setFoodBusy(false)
    }
  }

  const goTarget = async (destination: string, lat?: number, lon?: number) => {
    setBusy(true)
    setCandidates([])
    try {
      const payload: any = { destination, mode: cfg.mode || 'walk' }
      if (lat !== undefined && lon !== undefined) {
        payload.lat = lat
        payload.lon = lon
      }
      const r: any = await fmPost('/api/v2/world/go', payload, 25000)
      if (!r?.ok) throw new Error(r?.error || '规划失败')
      if (r.state) {
        setSt(r.state)
        if (r.state.lat && r.state.lon) setViewCenter({ lat: Number(r.state.lat), lon: Number(r.state.lon) })
      }
      setFollowFm(true)
      setPicked(null)
      toast.success(`已出发前往「${r.state?.target_name || destination}」`)
      loadAll()
    } catch (e: any) {
      toast.error(e.message)
    } finally {
      setBusy(false)
    }
  }

  const searchAndGo = async () => {
    const q = destInput.trim()
    if (!q) return
    setBusy(true)
    try {
      const res: any = await fmGet(`/api/v2/world/search?multi=1&q=${encodeURIComponent(q)}`, 30000)
      if (res?.ok === false) throw new Error(res.error || res.message || '地图搜索失败')
      const arr = res?.results || (res?.result ? [res.result] : [])
      if (!arr.length) {
        toast.error(`在真实地图里没找到「${q}」`)
        return
      }
      if (arr.length === 1 || arr[0]?.kind === 'preset') {
        await goTarget(arr[0].name || q, arr[0].lat, arr[0].lon)
        return
      }
      setCandidates(arr)
    } catch (e: any) {
      toast.error(e.message)
    } finally {
      setBusy(false)
    }
  }

  const stepNow = async () => {
    setBusy(true)
    try {
      const r: any = await fmPost('/api/v2/world/step', {}, 20000)
      if (r?.state) setSt(r.state)
      loadAll()
    } catch (e: any) {
      toast.error(e.message)
    } finally {
      setBusy(false)
    }
  }

  const rawStyle = cfg.tile_style || 'osm'
  const tileStyle = ['osm', 'hot', 'sat', 'amap'].includes(rawStyle) ? rawStyle : 'osm'
  const effTileStyle = (tileStyle === 'amap' && outOfChina(viewCenter.lat, viewCenter.lon)) ? 'osm' : tileStyle
  const toDisp = (lat: number, lon: number) => (effTileStyle === 'amap' ? wgs84ToGcj02(lat, lon) : { lat, lon })
  const fromDisp = (lat: number, lon: number) => (effTileStyle === 'amap' ? gcj02ToWgs84(lat, lon) : { lat, lon })
  const dispCenter = toDisp(viewCenter.lat, viewCenter.lon)
  const centerPx = llToWorldPx(dispCenter.lat, dispCenter.lon, zoom)
  const leftPx = centerPx.x - mapSize.w / 2
  const topPx = centerPx.y - mapSize.h / 2
  const maxTile = Math.pow(2, zoom)
  const tx0 = Math.floor(leftPx / 256)
  const ty0 = Math.floor(topPx / 256)
  const tx1 = Math.floor((leftPx + mapSize.w) / 256)
  const ty1 = Math.floor((topPx + mapSize.h) / 256)

  const tiles: { key: string; url: string; left: number; top: number }[] = []
  for (let tx = tx0; tx <= tx1; tx++) {
    for (let ty = ty0; ty <= ty1; ty++) {
      if (ty < 0 || ty >= maxTile) continue
      const wx = ((tx % maxTile) + maxTile) % maxTile
      tiles.push({
        key: `${effTileStyle}_${zoom}_${wx}_${ty}`,
        url: `/api/v2/world/tile?style=${encodeURIComponent(effTileStyle)}&z=${zoom}&x=${wx}&y=${ty}`,
        left: tx * 256 - leftPx,
        top: ty * 256 - topPx,
      })
    }
  }

  const toScreen = (lat: number, lon: number) => {
    const dc = toDisp(lat, lon)
    const p = llToWorldPx(dc.lat, dc.lon, zoom)
    return { x: p.x - leftPx, y: p.y - topPx }
  }

  const fmPos = st?.lat && st?.lon ? toScreen(Number(st.lat), Number(st.lon)) : null
  const tgtPos = st?.target_lat && st?.target_lon ? toScreen(Number(st.target_lat), Number(st.target_lon)) : null
  const pickedPos = picked ? toScreen(picked.lat, picked.lon) : null
  const trailPts = (st?.trail || []).map((p: number[]) => toScreen(p[0], p[1])).map((p: any) => `${p.x.toFixed(1)},${p.y.toFixed(1)}`).join(' ')
  const routePts = (st?.route_points || []).slice(Math.max(0, Number(st?.route_idx || 0))).map((p: number[]) => toScreen(p[0], p[1])).map((p: any) => `${p.x.toFixed(1)},${p.y.toFixed(1)}`).join(' ')

  return (
    <div className='space-y-4'>
      {loadErr && <ErrorState message={'世界足迹加载失败：' + loadErr} onRetry={loadAll} />}
      <PageHeader
        title='世界足迹'
        desc='接入 OpenStreetMap + OSRM 真实地球路网：FM 会沿真实街道自主漫游、看附近地标与维基实景，并与 QQ 聊天实时联动'
        actions={
          <div className='flex flex-wrap items-center gap-2'>
            <Button variant={cfg.enabled ? 'default' : 'outline'} size='sm'
              onClick={() => saveCfg({ enabled: !cfg.enabled }, cfg.enabled ? '已暂停自主漫步' : '已恢复自主漫步')}>
              {cfg.enabled ? '自主漫步：运行中' : '自主漫步：已暂停'}
            </Button>
            <Button variant={cfg.schedule_enabled !== false ? 'secondary' : 'outline'} size='sm'
              onClick={() => { saveCfg({ schedule_enabled: cfg.schedule_enabled === false }, cfg.schedule_enabled === false ? '已开启真人作息与三餐' : '已切回 24h 无休漫步'); setTimeout(loadAll, 300) }}>
              <Clock className='mr-1.5 size-3.5' />
              {cfg.schedule_enabled !== false ? '真人作息：已开启' : '真人作息：已关闭'}
            </Button>
            <Button variant='outline' size='sm' disabled={busy} onClick={stepNow}>
              <Play className='mr-1.5 size-3.5' />走一步
            </Button>
          </div>
        }
      />

      <div className='grid gap-4 lg:grid-cols-12'>
        <div className='lg:col-span-8 space-y-3'>
          <Card className='overflow-hidden'>
            <CardHeader className='pb-3'>
              <div className='flex flex-wrap items-center justify-between gap-2'>
                <div className='flex items-center gap-2 min-w-0'>
                  <Compass className='size-4 text-primary shrink-0' />
                  <CardTitle className='text-sm truncate'>
                    {st.city || '定位中'} · {st.road || st.place || '探索中'}
                  </CardTitle>
                  <Badge variant='secondary' className='font-mono text-[11px]'>
                    {st.lat ? `${Number(st.lat).toFixed(4)}, ${Number(st.lon).toFixed(4)}` : '—'}
                  </Badge>
                </div>
                <div className='flex items-center gap-1 rounded-lg border bg-muted/40 p-0.5'>
                  {(['walk', 'cycle', 'drive'] as const).map((m) => (
                    <button key={m} type='button' onClick={() => saveCfg({ mode: m }, '已切换移动速度')}
                      className={cn('rounded-md px-2.5 py-1 text-xs font-medium transition-all', cfg.mode === m ? 'bg-background text-primary shadow-2xs ring-1 ring-border/70' : 'text-muted-foreground hover:text-foreground')}>
                      {m === 'walk' ? '散步' : m === 'cycle' ? '单车' : '乘车'}
                    </button>
                  ))}
                </div>
                <div className='flex items-center gap-1 rounded-lg border bg-muted/40 p-0.5'>
                  {(['osm', 'hot', 'sat', 'amap'] as const).map((s) => (
                    <button key={s} type='button' onClick={() => saveCfg({ tile_style: s })}
                      className={cn('rounded-md px-2.5 py-1 text-xs font-medium transition-all', tileStyle === s ? 'bg-background text-foreground shadow-2xs ring-1 ring-border/70' : 'text-muted-foreground hover:text-foreground')}>
                      {s === 'osm' ? 'OSM' : s === 'hot' ? '彩色' : s === 'sat' ? '卫星' : '高德'}
                    </button>
                  ))}
                </div>
              </div>
              <div className='flex flex-wrap items-center gap-2 pt-2'>
                <div className='relative flex-1 min-w-[200px]'>
                  <Search className='pointer-events-none absolute top-2.5 left-2.5 size-3.5 text-muted-foreground' />
                  <Input value={destInput} onChange={(e) => setDestInput(e.target.value)}
                    onKeyDown={(e) => { if (e.key === 'Enter' && destInput.trim()) searchAndGo() }}
                    placeholder='城市 / 街道 / 景点…'
                    className='h-8 pl-8 text-xs' />
                </div>
                <Button size='sm' className='h-8' disabled={busy || !destInput.trim()} onClick={searchAndGo}>
                  <Navigation className='mr-1.5 size-3.5' />搜索 / 前往
                </Button>
                <Button variant={followFm ? 'secondary' : 'outline'} size='sm' className='h-8 text-xs'
                  onClick={() => { setFollowFm(true); if (st?.lat) setViewCenter({ lat: Number(st.lat), lon: Number(st.lon) }) }}>
                  居中跟随
                </Button>
              </div>
              {!!candidates.length && (
                <div className='flex flex-wrap items-center gap-1.5 rounded-lg border bg-muted/30 p-2 text-xs'>
                  <span className='text-[11px] text-muted-foreground'>选择具体地点：</span>
                  {candidates.map((c, idx) => (
                    <button key={idx} type='button' disabled={busy}
                      onClick={() => goTarget(c.name, c.lat, c.lon)}
                      className='rounded-md border bg-background px-2 py-1 text-[11px] hover:bg-primary hover:text-primary-foreground transition-colors max-w-[280px] truncate'
                      title={c.display}>
                      {c.name} <span className='opacity-60'>({Number(c.lat).toFixed(2)},{Number(c.lon).toFixed(2)})</span>
                    </button>
                  ))}
                  <button type='button' onClick={() => setCandidates([])} className='ml-auto text-muted-foreground hover:text-foreground'>
                    <X className='size-3.5' />
                  </button>
                </div>
              )}
              {!!presets.length && (
                <div className='flex items-center gap-1.5 overflow-x-auto pt-1 pb-0.5'>
                  {presets.map((p) => (
                    <button key={p.name} type='button' disabled={busy} onClick={() => goTarget(p.name, p.lat, p.lon)}
                      className='shrink-0 rounded-full border bg-muted/40 px-2.5 py-0.5 text-[11px] hover:bg-primary/10 hover:text-primary hover:border-primary/30 transition-colors'>
                      {p.name}
                    </button>
                  ))}
                </div>
              )}
            </CardHeader>

            <CardContent className='p-0'>
              <div
                ref={mapRef}
                className='relative h-[62dvh] max-h-[520px] min-h-[320px] w-full touch-none select-none overflow-hidden bg-slate-100 cursor-grab active:cursor-grabbing border-t sm:h-[520px] sm:max-h-none'
                onWheel={(e) => {
                  e.preventDefault()
                  const delta = e.deltaY < 0 ? 1 : -1
                  setZoom((z) => Math.max(4, Math.min(18, z + delta)))
                }}
                onPointerDown={(e) => {
                  dragRef.current = { active: true, sx: e.clientX, sy: e.clientY, cx: centerPx.x, cy: centerPx.y, moved: false }
                }}
                onPointerMove={(e) => {
                  if (!dragRef.current.active) return
                  const dx = e.clientX - dragRef.current.sx
                  const dy = e.clientY - dragRef.current.sy
                  if (Math.abs(dx) > 4 || Math.abs(dy) > 4) {
                    dragRef.current.moved = true
                    setFollowFm(false)
                  }
                  const llDisp = worldPxToLl(dragRef.current.cx - dx, dragRef.current.cy - dy, zoom)
                  setViewCenter(fromDisp(llDisp.lat, llDisp.lon))
                }}
                onPointerUp={(e) => {
                  const wasMoved = dragRef.current.moved
                  dragRef.current.active = false
                  if (!wasMoved && mapRef.current) {
                    const rect = mapRef.current.getBoundingClientRect()
                    const worldX = leftPx + (e.clientX - rect.left)
                    const worldY = topPx + (e.clientY - rect.top)
                    const llDisp = worldPxToLl(worldX, worldY, zoom)
                    setPicked(fromDisp(llDisp.lat, llDisp.lon))
                  }
                }}
                onPointerLeave={() => { dragRef.current.active = false }}
              >
                {tiles.map((t) => (
                  <img key={t.key} src={t.url} alt='' draggable={false}
                    className='pointer-events-none absolute'
                    style={{ left: t.left, top: t.top, width: 256, height: 256 }} />
                ))}

                <svg className='pointer-events-none absolute inset-0 h-full w-full'>
                  {routePts && <polyline points={routePts} fill='none' stroke='#3b82f6' strokeWidth='3.5' strokeDasharray='6 5' strokeOpacity='0.8' />}
                  {trailPts && <polyline points={trailPts} fill='none' stroke='#ef4444' strokeWidth='4.5' strokeLinecap='round' strokeLinejoin='round' strokeOpacity='0.9' />}
                  {tgtPos && (
                    <g transform={`translate(${tgtPos.x},${tgtPos.y})`}>
                      <circle r='7' fill='#10b981' stroke='#ffffff' strokeWidth='2' />
                    </g>
                  )}
                  {pickedPos && (
                    <g transform={`translate(${pickedPos.x},${pickedPos.y})`}>
                      <circle r='8' fill='#f59e0b' stroke='#ffffff' strokeWidth='2' />
                    </g>
                  )}
                  {fmPos && (
                    <g transform={`translate(${fmPos.x},${fmPos.y})`}>
                      <circle r='18' fill='#ef4444' fillOpacity='0.22' />
                      <circle r='9' fill='#dc2626' stroke='#ffffff' strokeWidth='3' />
                    </g>
                  )}
                </svg>

                {fmPos && (
                  <>
                    <div className='pointer-events-none absolute -translate-x-1/2 -translate-y-1/2 size-8 rounded-full bg-rose-500/30 animate-ping'
                      style={{ left: fmPos.x, top: fmPos.y }} />
                    <div className='pointer-events-none absolute -translate-x-1/2 -translate-y-[150%] rounded-full border border-white/25 bg-zinc-900 px-2.5 py-0.5 text-[11px] font-medium text-white shadow-md'
                      style={{ left: fmPos.x, top: fmPos.y }}>
                      FM 在这
                    </div>
                  </>
                )}

                {picked && (
                  <div className='absolute bottom-3 left-3 z-10 flex items-center gap-2 rounded-lg border bg-background/95 px-3 py-2 text-xs shadow-lg'>
                    <MapPin className='size-3.5 text-amber-500' />
                    <span className='font-mono'>{picked.lat.toFixed(4)}, {picked.lon.toFixed(4)}</span>
                    <Button size='sm' className='h-6 px-2 text-[11px]' disabled={busy}
                      onClick={(e) => { e.stopPropagation(); goTarget(`${picked.lat.toFixed(4)},${picked.lon.toFixed(4)}`, picked.lat, picked.lon) }}>
                      派 FM 去这
                    </Button>
                    <button type='button' onClick={(e) => { e.stopPropagation(); setPicked(null) }} className='text-muted-foreground hover:text-foreground'>
                      <X className='size-3.5' />
                    </button>
                  </div>
                )}

                <div className='absolute right-3 bottom-3 z-10 flex flex-col gap-1'>
                  <Button variant='secondary' size='icon' className='size-8 shadow' onClick={() => setZoom((z) => Math.min(18, z + 1))}>
                    <Plus className='size-4' />
                  </Button>
                  <Button variant='secondary' size='icon' className='size-8 shadow' onClick={() => setZoom((z) => Math.max(4, z - 1))}>
                    <Minus className='size-4' />
                  </Button>
                </div>

                <div className='pointer-events-none absolute top-3 left-3 flex items-center gap-2 rounded-full border bg-background px-3 py-1 text-[11px] text-foreground shadow-sm'>
                  <span className={cn('size-2 rounded-full', st.life_phase === 'sleep' ? 'bg-indigo-500' : (['breakfast','lunch','afternoon_tea','dinner'].includes(st.life_phase) ? 'bg-amber-500' : 'bg-emerald-500'))} />
                  <span className='font-medium'>
                    {st.life_phase === 'sleep'
                      ? `💤 ${st.life_label || '夜间休息睡觉'} (${st.life_bj_time || ''})`
                      : (['breakfast','lunch','afternoon_tea','dinner'].includes(st.life_phase)
                          ? `🍜 ${st.life_label || '吃饭中'}${st.meal_info?.food_name ? `：${st.meal_info.food_name}` : ''}`
                          : (st.target_name ? `前往「${st.target_name}」· 剩 ${Math.round(Number(st.remaining_m || 0))}m` : '自由漫步中'))}
                  </span>
                  <span className='text-muted-foreground font-mono'>{(Number(st.total_walked_m || 0) / 1000).toFixed(2)} km</span>
                </div>
              </div>
            </CardContent>
          </Card>
        </div>

        <div className='lg:col-span-4 space-y-4'>
          <Card>
            <CardHeader className='pb-2'>
              <div className='flex items-center justify-between gap-2'>
                <div>
                  <CardTitle className='text-sm'>今日作息与各地美食</CardTitle>
                  <CardDescription className='text-xs'>
                    北京时间 {st.life_bj_time || '--:--'} · {st.life_label || '漫步中'}
                  </CardDescription>
                </div>
                <Badge variant={st.life_phase === 'sleep' ? 'secondary' : 'default'} className='text-[11px]'>
                  {st.life_phase === 'sleep' ? '睡觉休息中' : (['breakfast','lunch','afternoon_tea','dinner'].includes(st.life_phase) ? '干饭时间' : '出门溜达')}
                </Badge>
              </div>
            </CardHeader>
            <CardContent className='space-y-3 text-xs'>
              <div className='rounded-lg border bg-muted/30 p-2.5 space-y-1.5'>
                <div className='flex items-center justify-between'>
                  <span className='text-muted-foreground'>当前/最近吃到的当地美食</span>
                  <span className='font-mono text-[10px] text-muted-foreground'>今日已分享 {cfg.auto_share_sent_today ?? 0}/{cfg.auto_share_daily_limit ?? 2}</span>
                </div>
                <div className='font-medium text-foreground'>
                  {st.meal_info?.food_name ? `${st.meal_info.city || st.city || ''} · ${st.meal_info.food_name}` : '暂未开饭（到饭点或点下方按钮立即解锁当地美食）'}
                </div>
                <div className='flex flex-wrap items-center gap-2 pt-1'>
                  <Button size='sm' variant={cfg.auto_share_enabled !== false ? 'secondary' : 'outline'} className='h-7 text-[11px]'
                    onClick={() => saveCfg({ auto_share_enabled: cfg.auto_share_enabled === false }, cfg.auto_share_enabled === false ? '已开启饭点私聊分享美食' : '已关闭饭点自动分享')}>
                    {cfg.auto_share_enabled !== false ? '饭点自动私聊分享：开' : '饭点自动私聊分享：关'}
                  </Button>
                  <Button size='sm' variant='outline' className='h-7 text-[11px]' disabled={foodBusy} onClick={() => shareFoodNow(false)}>
                    <Sparkles className='mr-1 size-3' />{foodBusy ? '拍照分享中…' : '立即干饭并分享'}
                  </Button>
                </div>
              </div>
              <div className='space-y-1'>
                <div className='text-[11px] font-medium text-muted-foreground'>每日行程时刻表（北京时间）</div>
                <div className='grid grid-cols-1 gap-1'>
                  {(Array.isArray(st.schedule_slots) ? st.schedule_slots : []).filter((sl: any) => sl.phase !== 'explore' || ['08:30-11:45','13:00-15:00','15:40-17:45','19:00-23:30'].includes(sl.window)).map((sl: any, i: number) => {
                    const active = st.life_phase === sl.phase && (!sl.window || st.life_window === sl.window)
                    return (
                      <div key={i} className={cn('flex items-center justify-between rounded px-2 py-1 text-[11px]', active ? 'bg-primary/10 text-primary font-medium' : 'text-muted-foreground')}>
                        <span className='font-mono'>{sl.window}</span>
                        <span>{sl.label}</span>
                      </div>
                    )
                  })}
                </div>
              </div>
            </CardContent>
          </Card>

          {!!(st.nearby_wiki && st.nearby_wiki.length) && (
            <Card>
              <CardHeader className='pb-2'>
                <CardTitle className='text-sm'>周边真实地标与百科实景</CardTitle>
                <CardDescription className='text-xs'>到达坐标附近自动检索的 Wikimedia 景点</CardDescription>
              </CardHeader>
              <CardContent className='space-y-2.5'>
                {st.nearby_wiki.slice(0, 4).map((w: any, idx: number) => (
                  <div key={idx} className='flex gap-2.5 rounded-lg border p-2 text-xs hover:bg-muted/30 transition-colors'>
                    {w.thumb && (
                      <img
                        src={`/api/v2/world/wiki_img?url=${encodeURIComponent(w.thumb)}`}
                        alt={w.title}
                        className='size-14 rounded object-cover shrink-0 bg-muted cursor-pointer'
                        onClick={() => w.lat && w.lon && (setFollowFm(false), setViewCenter({ lat: Number(w.lat), lon: Number(w.lon) }), setZoom(16))}
                      />
                    )}
                    <div className='min-w-0 flex-1 space-y-0.5'>
                      <div className='flex items-center justify-between gap-2'>
                        <span className='font-semibold truncate'>{w.title}</span>
                        {w.lat && w.lon && (
                          <button type='button' disabled={busy}
                            onClick={() => goTarget(w.title, Number(w.lat), Number(w.lon))}
                            className='shrink-0 rounded border px-1.5 py-0.5 text-[10px] text-primary hover:bg-primary hover:text-primary-foreground transition-colors'>
                            去逛这
                          </button>
                        )}
                      </div>
                      <p className='line-clamp-2 text-muted-foreground leading-relaxed'>{w.summary || '真实地理地标'}</p>
                    </div>
                  </div>
                ))}
              </CardContent>
            </Card>
          )}

          <Card>
            <CardHeader className='pb-2'>
              <CardTitle className='text-sm'>漫步手账（最近 {diary.length} 条）</CardTitle>
              <CardDescription className='text-xs'>支持鼠标滚轮缩放，点击手账可回看当时足迹位置</CardDescription>
            </CardHeader>
            <CardContent className='max-h-[420px] overflow-y-auto space-y-2 pr-1'>
              {diary.length ? diary.map((item: any) => {
                const modeTxt = item.mode === 'drive' ? '兜风' : (item.mode === 'cycle' ? '单车' : '散步')
                return (
                  <div key={item.id}
                    onClick={() => { if (item.lat && item.lon) { setFollowFm(false); setViewCenter({ lat: Number(item.lat), lon: Number(item.lon) }); setZoom(16) } }}
                    className='rounded-lg border bg-muted/20 p-2.5 text-xs space-y-1.5 cursor-pointer hover:bg-muted/40 transition-colors'>
                    <div className='flex items-center justify-between gap-2 text-[11px] text-muted-foreground'>
                      <div className='flex items-center gap-1.5 min-w-0'>
                        <span className='shrink-0 rounded bg-primary/10 px-1.5 py-0.5 text-[10px] font-medium text-primary'>{modeTxt}</span>
                        <span className='truncate'>{item.city || '旅途中'} · {item.road || item.place || ''}</span>
                      </div>
                      <span className='shrink-0 font-mono text-[10px]'>{item.time_str}</span>
                    </div>
                    <p className='leading-relaxed text-foreground'>{item.note}</p>
                  </div>
                )
              }) : <Empty>FM 正在迈出第一步…</Empty>}
            </CardContent>
          </Card>
        </div>
      </div>
    </div>
  )
}
