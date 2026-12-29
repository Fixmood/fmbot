import { useCallback, useEffect, useState } from 'react'
import { toast } from 'sonner'
import { Copy, EyeOff, LogOut, MessageCircle, RotateCcw, Star, Users } from 'lucide-react'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card'
import { Input } from '@/components/ui/input'
import { Sheet, SheetContent, SheetDescription, SheetHeader, SheetTitle } from '@/components/ui/sheet'
import { Switch } from '@/components/ui/switch'
import { cn } from '@/lib/utils'
import { copyText as copyTextUtil, fmGet, fmPost, fmtNum, relTime } from '@/lib/fm-api'
import { confirmAsk, Empty, ErrorState, PageHeader, PageSkeleton, QQAvatar, RefreshStamp } from './app'

// B组：点头像/私聊按钮跳实时聊天对应私聊（ChatPage 读 sessionStorage fm-chat-target）
export function jumpPrivateChat(uid: string) {
  if (!uid) return
  try { sessionStorage.setItem('fm-chat-target', JSON.stringify({ id: String(uid), kind: 'private' })) } catch {}
  window.location.hash = '#/chat'
}
// B组：发言趋势图（近30天按日柱状，profile.trend 来自后端 member_profile）
export function TrendChart({ trend }: { trend?: { date: string; messages: number }[] }) {
  const rows = trend || []
  if (!rows.length) return <Empty>暂无趋势数据</Empty>
  const max = Math.max(1, ...rows.map((r) => r.messages || 0))
  const total7 = rows.slice(-7).reduce((a, r) => a + (r.messages || 0), 0)
  const total30 = rows.reduce((a, r) => a + (r.messages || 0), 0)
  return (
    <div>
      <div className='mb-1 flex justify-between text-[11px] text-muted-foreground'>
        <span>近7天 {fmtNum(total7)} 条 · 近30天 {fmtNum(total30)} 条</span><span>峰值 {fmtNum(max)}/天</span>
      </div>
      <div className='flex h-24 items-end gap-[2px] rounded-lg border bg-muted/20 p-2' role='img' aria-label={`近30天发言趋势，峰值每天 ${max} 条`}>
        {rows.map((r) => (
          <div key={r.date} title={`${r.date}：${r.messages} 条`} className='min-w-0 flex-1 rounded-t bg-primary/70 hover:bg-primary'
            style={{ height: `${Math.max(r.messages ? 6 : 2, ((r.messages || 0) / max) * 100)}%` }} />
        ))}
      </div>
      <div className='mt-1 flex justify-between font-mono text-[10px] text-muted-foreground'>
        <span>{rows[0]?.date?.slice(5)}</span><span>{rows[rows.length - 1]?.date?.slice(5)}</span>
      </div>
    </div>
  )
}
function PerGroupBars({ rows, resolve }: { rows?: any[]; resolve: (id: any, fb?: string) => string }) {
  const list = [...(rows || [])].sort((a, b) => (b.messages || 0) - (a.messages || 0))
  if (!list.length) return <Empty>暂无各群发言数据</Empty>
  const total = list.reduce((a, g) => a + (g.messages || 0), 0) || 1
  const max = Math.max(1, ...list.map((g) => g.messages || 0))
  return (
    <div className='space-y-1.5'>
      {list.slice(0, 12).map((g) => {
        const share = g.share ?? Math.round((g.messages || 0) * 1000 / total) / 10
        return (
          <div key={g.chat_id} className='text-xs'>
            <div className='flex items-center justify-between gap-2'>
              <span className='min-w-0 truncate'>{resolve(g.chat_id, g.name)} <span className='font-mono text-[10px] text-muted-foreground'>{g.chat_id}</span></span>
              <span className='shrink-0 font-mono font-semibold'>{fmtNum(g.messages)} 条 · {share}%</span>
            </div>
            <div className='mt-0.5 h-1.5 overflow-hidden rounded bg-muted'><div className='h-full rounded bg-primary/70' style={{ width: `${((g.messages || 0) / max) * 100}%` }} /></div>
          </div>
        )
      })}
      {list.length > 12 && <p className='text-[11px] text-muted-foreground'>其余 {list.length - 12} 个会话共 {fmtNum(list.slice(12).reduce((a, g) => a + (g.messages || 0), 0))} 条</p>}
    </div>
  )
}

/* ── 9. 群与房间 ── */
type GrpFilter = 'all' | 'qq' | 'private' | 'other'

export function GroupsPage() {
  const [groups, setGroups] = useState<any[]>([])
  const [hiddenCount, setHiddenCount] = useState(0)
  const [qqOnlineCount, setQqOnlineCount] = useState(0)
  const [filter, setFilter] = useState<GrpFilter>('all')
  const [q, setQ] = useState('')
  const [detail, setDetail] = useState<any>(null)
  const [rename, setRename] = useState('')
  const [busyLeave, setBusyLeave] = useState(false)
  const [loading, setLoading] = useState(true)
  const [err, setErr] = useState('')
  const [loadedAt, setLoadedAt] = useState(0)
  const [capBusy, setCapBusy] = useState('')
  const [saveBusy, setSaveBusy] = useState(false)
  const [view, setView] = useState<'list' | 'switches'>('list')
  const [switchBusy, setSwitchBusy] = useState('')

  const load = useCallback(async () => {
    setLoading(true)
    try {
      const r = await fmGet('/api/v2/groups')
      setGroups(r.items || r.groups || [])
      setHiddenCount(Number(r.hidden_count || 0))
      setQqOnlineCount(Number(r.qq_online_count || 0))
      setErr(''); setLoadedAt(Date.now())
    } catch (e: any) { setErr(e.message) } finally { setLoading(false) }
  }, [])
  useEffect(() => { load() }, [load])

  const openGroup = async (grp: any) => {
    const gid = String(grp.group_id)
    if (grp.platform === 'private') {
      setDetail({ ...grp, group_id: gid, name: grp.name || gid, capabilities: {}, catalog: [] })
      setRename(grp.name || '')
      return
    }
    try {
      const [g, cap] = await Promise.all([
        fmGet('/api/v2/group?group_id=' + encodeURIComponent(gid)).catch(() => ({})),
        fmGet('/api/v2/group/capability?id=' + encodeURIComponent(gid)).catch(() => ({ capabilities: {}, catalog: [] })),
      ])
      const name = grp.name || g.name || gid
      setDetail({
        ...grp,
        ...g,
        group_id: gid,
        name,
        capabilities: cap.capabilities || g.capabilities || {},
        catalog: cap.catalog || [],
      })
      setRename(grp.name || g.name || '')
    } catch (e: any) { toast.error('读取失败：' + e.message) }
  }

  const saveName = async () => {
    if (!detail || !rename.trim() || saveBusy) return
    setSaveBusy(true)
    try {
      await fmPost('/api/v2/group/rename', { group_id: detail.group_id, name: rename.trim() })
      setDetail((d: any) => d ? { ...d, name: rename.trim() } : d)
      toast.success('群名已更新')
      load()
    } catch (e: any) { toast.error('保存失败：' + e.message) } finally { setSaveBusy(false) }
  }

  const toggleCap = async (feat: string, enabled: boolean) => {
    if (!detail || capBusy) return
    const prev = !!detail.capabilities?.[feat]
    setCapBusy(feat)
    setDetail((d: any) => ({ ...d, capabilities: { ...(d.capabilities || {}), [feat]: enabled } }))
    try {
      await fmPost('/api/v2/group/capability', { group_id: detail.group_id, feature: feat, enabled })
      toast.success(`已${enabled ? '开启' : '关闭'} ${feat}`)
    } catch (e: any) {
      setDetail((d: any) => ({ ...d, capabilities: { ...(d.capabilities || {}), [feat]: prev } }))
      toast.error('切换失败，已还原：' + e.message)
    } finally { setCapBusy('') }
  }

  // 开关总览切换：存图/复读/拟人/发言白名单四项均经后端真写并回读
  const toggleGroupSwitch = async (g: any, feat: string, enabled: boolean) => {
    const key = `${g.group_id}:${feat}`
    if (switchBusy) return
    const prev = g.switches?.[feat]?.enabled
    setSwitchBusy(key)
    setGroups((prevList) => prevList.map((x) => String(x.group_id) === String(g.group_id)
      ? { ...x, humanlike: feat === 'humanlike' ? enabled : x.humanlike, switches: { ...(x.switches || {}), [feat]: { ...(x.switches?.[feat] || {}), enabled } } } : x))
    try {
      const r: any = await fmPost('/api/v2/group/capability', { group_id: g.group_id, feature: feat, enabled })
      toast.success(`「${g.name || g.group_id}」${{ repeat: '复读', humanlike: '拟人', image_stash: '存图', whitelist: '发言白名单' }[feat] || feat}已${enabled ? '开启' : '关闭'}${r?.verified === false ? '（回读未确认，请刷新复查）' : ''}`)
    } catch (e: any) {
      setGroups((prevList) => prevList.map((x) => String(x.group_id) === String(g.group_id)
        ? { ...x, humanlike: feat === 'humanlike' ? prev : x.humanlike, switches: { ...(x.switches || {}), [feat]: { ...(x.switches?.[feat] || {}), enabled: prev } } } : x))
      toast.error('切换失败，已还原：' + e.message)
    } finally { setSwitchBusy('') }
  }
  const handleLeave = async (mode: 'hide' | 'leave') => {
    if (!detail) return
    const gid = String(detail.group_id)
    const gname = detail.name || gid
    if (mode === 'hide') {
      if (!(await confirmAsk('仅从列表隐藏？', `将把「${gname}」(${gid}) 从列表隐藏（不会退群或删好友，可随时在右上角恢复）。`))) return
    } else {
      const warn = detail.in_group
        ? `即将让 FM 正式退出 QQ 群「${gname}」(${gid})，并清理拟人开关与隐藏记录！退群后无法自动加回。`
        : detail.platform === 'private' && detail.is_friend
          ? `即将删除 QQ 好友「${gname}」(${gid}) 并移出列表，操作不可撤销！`
          : detail.platform === 'matrix' && gid.startsWith('!')
            ? `即将让 FM 正式退出 Matrix 房间「${gname}」并移除记录。`
            : `即将将记录「${gname}」(${gid}) 移出列表。`
      const title = detail.in_group
        ? '确认退出该群并删除？'
        : (detail.platform === 'private' && detail.is_friend ? '确认删除该好友？' : '确认移出该房间？')
      if (!(await confirmAsk(title, warn, true))) return
    }
    setBusyLeave(true)
    try {
      const r: any = await fmPost('/api/v2/group/leave', { group_id: gid, mode })
      toast.success(r?.note || (mode === 'hide' ? '已隐藏' : '已退出并移除'))
      setDetail(null)
      await load()
    } catch (e: any) { toast.error('操作失败：' + e.message) }
    finally { setBusyLeave(false) }
  }

  const restoreAll = async () => {
    try {
      await fmPost('/api/v2/group/leave', { mode: 'restore_all' })
      toast.success('已恢复全部隐藏的群与房间')
      await load()
    } catch (e: any) { toast.error('恢复失败：' + e.message) }
  }

  const qqList = groups.filter((g) => g.platform === 'qq' && g.in_group)
  const privateList = groups.filter((g) => g.platform === 'private')
  const otherList = groups.filter((g) => !(g.platform === 'qq' && g.in_group) && g.platform !== 'private')
  const list = [...groups].sort((a, b) => String(b.last_at || '').localeCompare(String(a.last_at || '')) || (b.today_messages || 0) - (a.today_messages || 0)).filter((g) => {
    if (filter === 'qq' && !(g.platform === 'qq' && g.in_group)) return false
    if (filter === 'private' && g.platform !== 'private') return false
    if (filter === 'other' && ((g.platform === 'qq' && g.in_group) || g.platform === 'private')) return false
    return !q.trim() || `${g.name || ''} ${g.group_id}`.toLowerCase().includes(q.toLowerCase())
  })
  const capItems = (detail?.catalog && detail.catalog.length)
    ? detail.catalog
    : Object.keys(detail?.capabilities || {}).map((id) => ({ id, label: id }))

  return (
    <div className='space-y-6'>
      <PageHeader
        title='群与房间'
        desc={`QQ 在群 ${qqOnlineCount || qqList.length} 个 · QQ 私聊 ${privateList.length} 个 · 共 ${groups.length} 项`}
        actions={
          <>
            {hiddenCount > 0 && (
              <Button variant='outline' size='sm' onClick={restoreAll}>
                <RotateCcw className='mr-1.5 size-3.5' />恢复隐藏 ({hiddenCount})
              </Button>
            )}
            <Input value={q} onChange={(e) => setQ(e.target.value)} onKeyDown={(e) => { if (e.key === 'Escape') setQ('') }} placeholder='搜名称 / QQ 号…' className='h-9 w-full min-w-0 sm:w-56' />
            {q && <Button variant='ghost' size='sm' onClick={() => setQ('')}>清除</Button>}
            <RefreshStamp at={loadedAt} busy={loading} onRefresh={load} />
          </>
        }
      />

      <div className='inline-flex flex-wrap rounded-lg bg-muted p-1'>
        {[
          { id: 'all' as GrpFilter, label: '全部', count: groups.length },
          { id: 'qq' as GrpFilter, label: 'QQ 群', count: qqList.length },
          { id: 'private' as GrpFilter, label: 'QQ 私聊', count: privateList.length },
          { id: 'other' as GrpFilter, label: 'Matrix 与历史', count: otherList.length },
        ].map((f) => (
          <button key={f.id} type='button' onClick={() => setFilter(f.id)}
            className={cn('rounded-md px-3 py-1.5 text-xs font-medium transition-colors',
              filter === f.id ? 'bg-background text-foreground shadow-xs' : 'text-muted-foreground hover:text-foreground')}>
            {f.label} <span className='ml-1 font-mono text-[11px] opacity-70'>{f.count}</span>
          </button>
        ))}
      </div>

      <div className='inline-flex rounded-lg bg-muted p-1'>
        {[{ id: 'list' as const, label: '群列表' }, { id: 'switches' as const, label: '每群开关总览' }].map((v) => (
          <button key={v.id} type='button' onClick={() => setView(v.id)}
            className={cn('rounded-md px-3 py-1.5 text-xs font-medium transition-colors', view === v.id ? 'bg-background text-foreground shadow-xs' : 'text-muted-foreground hover:text-foreground')}>{v.label}</button>
        ))}
      </div>
      {view === 'switches' && (
        <Card>
          <CardHeader className='pb-2'><CardTitle className='text-base'>每群开关总览（{qqList.filter((g) => !q.trim() || `${g.name || ''} ${g.group_id}`.toLowerCase().includes(q.toLowerCase())).length} 群）</CardTitle>
            <p className='text-xs text-muted-foreground'>四项均可直接切换并真实生效：存图与群内「关闭存图/开启存图」同一状态；发言白名单关掉后 FM 在该群不发言。</p></CardHeader>
          <CardContent className='overflow-x-auto px-3 sm:px-6'>
            <table className='w-full text-sm sm:min-w-[640px]'>
              <thead><tr className='border-b text-left text-xs text-muted-foreground'>
                <th className='py-2 pr-1 font-medium sm:pr-3'>群</th>
                {['存图', '复读', '拟人', '发言白名单'].map((h) => <th key={h} className='px-0.5 py-2 text-center text-[11px] font-medium sm:px-3 sm:text-xs'>{h === '发言白名单' ? <><span className='sm:hidden'>白名单</span><span className='hidden sm:inline'>发言白名单</span></> : h}</th>)}
              </tr></thead>
              <tbody>
                {qqList.filter((g) => !q.trim() || `${g.name || ''} ${g.group_id}`.toLowerCase().includes(q.toLowerCase())).map((g) => {
                  const sw = g.switches || {}
                  const cell = (feat: string, fallback?: boolean | null) => {
                    const info = sw[feat] || {}
                    const enabled = info.enabled ?? fallback ?? null
                    const writable = info.writable !== false && enabled !== null
                    return (
                      <td key={feat} className='px-0.5 py-2.5 text-center sm:px-3'>
                        <span className='inline-flex flex-col items-center gap-0.5'>
                          <Switch checked={!!enabled} disabled={!writable || switchBusy === `${g.group_id}:${feat}`}
                            aria-label={`${g.name || g.group_id} ${feat} 开关`}
                            onCheckedChange={(v) => toggleGroupSwitch(g, feat, v)} />
                          <span className='text-[10px] text-muted-foreground'>{enabled === null ? '未知' : enabled ? '开' : '关'}{!writable && enabled !== null ? ' · 只读' : ''}</span>
                        </span>
                      </td>
                    )
                  }
                  return (
                    <tr key={g.group_id} className='border-b last:border-0 hover:bg-muted/30'>
                      <td className='py-2.5 pr-1 sm:pr-3'><div className='flex items-center gap-2.5 min-w-0'>
                        <QQAvatar id={g.group_id} name={g.name} group className='hidden size-8 shrink-0 sm:inline-flex' />
                        <span className='min-w-0'><span className='block max-w-[92px] truncate font-medium sm:max-w-none'>{g.name || g.group_id}</span>
                        <span className='block font-mono text-[11px] text-muted-foreground'>{g.group_id}<span className='hidden sm:inline'> · {fmtNum(g.messages || 0)} 条</span></span></span></div></td>
                      {cell('image_stash', true)}
                      {cell('repeat', true)}
                      {cell('humanlike', !!g.humanlike)}
                      {cell('whitelist', g.registry_active ?? null)}
                    </tr>
                  )
                })}
              </tbody>
            </table>
            {!qqList.length && <Empty>暂无在群的 QQ 群</Empty>}
            <p className='mt-3 text-[11px] leading-relaxed text-muted-foreground'>存图默认开启，群内发「关闭存图 / 开启存图 / 存图状态」与此处同一开关。发言白名单以 fmbot active_groups 为准，此处切换即时生效并持久化。</p>
          </CardContent>
        </Card>
      )}
      {view === 'list' && (loading && !groups.length ? <PageSkeleton /> : err && !groups.length ? <ErrorState message={'群列表加载失败：' + err} onRetry={load} /> : (<>
      <div className='grid gap-4 sm:grid-cols-2 lg:grid-cols-3'>
        {list.map((g) => {
          const isQQ = g.platform === 'qq' && g.in_group
          const isPriv = g.platform === 'private'
          const badgeText = isQQ ? '在群' : (isPriv ? (g.is_friend ? '好友' : '私聊') : (g.platform === 'matrix' ? 'Matrix' : '历史'))
          return (
            <Card key={`${g.platform}:${g.group_id}`} role='button' tabIndex={0} onClick={() => openGroup(g)} onKeyDown={(e) => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); openGroup(g) } }} className='cursor-pointer transition-colors hover:bg-muted/40 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring'>
              <CardHeader className='flex flex-row items-start justify-between gap-3 pb-3'>
                <div className='flex items-center gap-3 min-w-0'>
                  <button type='button' aria-label={isPriv ? `与 ${g.name || g.group_id} 私聊` : undefined} title={isPriv ? '点头像进私聊' : undefined}
                    onClick={(e) => { if (isPriv) { e.stopPropagation(); jumpPrivateChat(String(g.group_id)) } }} className='shrink-0 rounded-full'>
                    <QQAvatar id={g.group_id} name={g.name} group={isQQ} className='size-10' />
                  </button>
                  <div className='min-w-0'>
                    <CardTitle className='truncate text-base'>{g.name || g.group_id}</CardTitle>
                    <div className='mt-0.5 truncate font-mono text-xs text-muted-foreground'>{g.group_id}</div>
                  </div>
                </div>
                <Badge variant={isQQ ? 'default' : (isPriv && g.is_friend ? 'secondary' : 'outline')} className='shrink-0'>{badgeText}</Badge>
              </CardHeader>
              <CardContent className='pt-0'>
                <div className='flex items-center justify-between gap-2 border-t pt-2.5 text-xs text-muted-foreground'>
                  {isPriv ? (
                    <span>QQ 私聊 · {fmtNum(g.messages || 0)} 条消息</span>
                  ) : (
                    <span className='inline-flex items-center gap-1'>
                      <Users className='size-3.5' />
                      {g.member_count ? `${g.member_count}/${g.max_member_count || '-'} 人` : '—'}
                      <span className='mx-1'>·</span>
                      {fmtNum(g.messages || 0)} 条消息
                    </span>
                  )}
                  {g.humanlike && <Badge variant='secondary' className='text-[10px]'>拟人中</Badge>}
                </div>
                <div className='mt-1.5 flex flex-wrap gap-x-2 text-[11px] text-muted-foreground'>
                  <span>今日 {fmtNum(g.today_messages || 0)} 条</span>
                  <span>FM 回复 {fmtNum(g.fm_replies_today || 0)}</span>
                  {g.last_at && <span>最近活跃 {relTime(g.last_at)}</span>}
                </div>
                <div className='mt-2 flex gap-1.5' onClick={(e) => e.stopPropagation()}>
                  <Button size='sm' variant='outline' className='h-7 flex-1 text-xs' onClick={() => {
                    try { sessionStorage.setItem('fm-chat-target', JSON.stringify({ id: String(g.group_id), kind: isPriv ? 'private' : 'group' })) } catch {}
                    window.location.hash = '#/chat'
                  }}>聊天</Button>
                  {!isPriv && <Button size='sm' variant='outline' className='h-7 flex-1 text-xs' onClick={() => { window.location.hash = '#/report' }}>日报</Button>}
                  {isQQ && <Button size='sm' variant='outline' className='h-7 flex-1 text-xs' onClick={() => setView('switches')}>开关</Button>}
                </div>
              </CardContent>
            </Card>
          )
        })}
      </div>
      {!list.length && <Card><CardContent><Empty>{q ? `没有匹配「${q}」的群或房间` : '暂无群或房间'}</Empty></CardContent></Card>}
      </>))}

      <Sheet open={!!detail} onOpenChange={(o) => { if (!o) setDetail(null) }}>
        <SheetContent>
          <SheetHeader>
            <SheetTitle>{detail?.name || detail?.group_id}</SheetTitle>
            <SheetDescription className='font-mono'>{detail?.platform === 'private' ? 'QQ' : 'ID'} {detail?.group_id}</SheetDescription>
          </SheetHeader>
          <div className='mt-4 space-y-6 overflow-y-auto px-4 pb-6'>
            <div className={cn('grid gap-2 text-xs', detail?.platform === 'private' ? 'grid-cols-2' : 'grid-cols-3')}>
              {detail?.platform !== 'private' && (
                <div className='rounded-lg border p-3'><div className='text-muted-foreground'>群人数</div><div className='mt-1 text-sm font-bold'>{detail?.member_count ? `${detail.member_count}/${detail.max_member_count || '-'}` : '—'}</div></div>
              )}
              <div className='rounded-lg border p-3'><div className='text-muted-foreground'>累计消息</div><div className='mt-1 text-sm font-bold'>{fmtNum(detail?.messages)}</div></div>
              <div className='rounded-lg border p-3'><div className='text-muted-foreground'>拟人模式</div><div className='mt-1 text-sm font-bold'>{detail?.humanlike ? '已开启' : '未开启'}</div></div>
            </div>
            <div className='space-y-2'>
              <div className='text-xs font-medium text-muted-foreground'>备注名称</div>
              <div className='flex gap-2'>
                <Input value={rename} onChange={(e) => setRename(e.target.value)} />
                <Button onClick={saveName} disabled={saveBusy || !rename.trim()}>{saveBusy ? '保存中…' : '保存'}</Button>
              </div>
            </div>
            {detail?.platform !== 'private' && (
              <div className='space-y-2'>
                <div className='text-xs font-medium text-muted-foreground'>群能力开关（含拟人；存图/发言白名单见「每群开关总览」）</div>
                <div className='divide-y rounded-lg border px-3'>
                  {capItems.map((c: any) => (
                    <div key={c.id} className='flex items-center justify-between py-3 text-sm'>
                      <div>
                        <div>{c.label || c.id}</div>
                        {c.label && c.label !== c.id && <div className='font-mono text-[11px] text-muted-foreground'>{c.id}</div>}
                      </div>
                      <Switch checked={!!detail?.capabilities?.[c.id]} disabled={capBusy === c.id} onCheckedChange={(v) => toggleCap(c.id, v)} />
                    </div>
                  ))}
                  {!capItems.length && <Empty>暂无独立能力项</Empty>}
                </div>
              </div>
            )}
            <div className='space-y-2 rounded-lg border border-destructive/40 bg-destructive/5 p-3'>
              <div className='text-xs font-medium text-destructive'>移出与退出管理</div>
              <p className='text-xs text-muted-foreground'>「仅隐藏」只从列表移除；右侧按钮会让 FM 真正退群 / 删好友 / 退房。</p>
              <div className='flex flex-wrap gap-2 pt-1'>
                <Button variant='outline' size='sm' disabled={busyLeave} onClick={() => handleLeave('hide')}>
                  <EyeOff className='mr-1.5 size-3.5' />仅隐藏
                </Button>
                <Button variant='destructive' size='sm' disabled={busyLeave} onClick={() => handleLeave('leave')}>
                  <LogOut className='mr-1.5 size-3.5' />
                  {detail?.in_group
                    ? '退出群聊并删除'
                    : (detail?.platform === 'private' && detail?.is_friend
                      ? '删除好友并移出'
                      : (detail?.platform === 'matrix' && String(detail?.group_id || '').startsWith('!') ? '退出房间并删除' : '移出记录'))}
                </Button>
              </div>
            </div>
          </div>
        </SheetContent>
      </Sheet>

    </div>
  )
}

/* ── 10. 文库与赛文 ── */
export function LibraryPage() {
  const [q, setQ] = useState('')
  const [offset, setOffset] = useState(0)
  const [libRes, setLibRes] = useState<any>({ items: [], total: 0, has_more: false })
  const [contestRes, setContestRes] = useState<any>({ list: [], today_items: [], today_count: 0 })
  const [reader, setReader] = useState<any>(null)
  const [contestDetail, setContestDetail] = useState<any>(null)
  const [todayDetail, setTodayDetail] = useState<any>(null)
  const [todayLoading, setTodayLoading] = useState(false)
  const [libLoading, setLibLoading] = useState(true)
  const [libErr, setLibErr] = useState('')
  const [contestErr, setContestErr] = useState('')
  // B组：文库收藏/最近打开（本机 localStorage 持久化）+ 只看收藏
  const [favs, setFavs] = useState<any[]>(() => { try { return JSON.parse(localStorage.getItem('fm-library-favs') || '[]') } catch { return [] } })
  const [recentOpened, setRecentOpened] = useState<any[]>(() => { try { return JSON.parse(localStorage.getItem('fm-library-recent') || '[]') } catch { return [] } })
  const [onlyFavs, setOnlyFavs] = useState(false)
  const [difficulty, setDifficulty] = useState('')
  const [category, setCategory] = useState('')
  const [sendGroups, setSendGroups] = useState<any[]>([])
  const [sendGid, setSendGid] = useState('')
  const cleanTitle = (t: string) => String(t || '').replace(/[（(][^）)]*(感谢|求月票|求订阅|求推荐|盟主|打赏|加更)[^）)]*[）)]/g, '').replace(/\s*[-—_]\s*(番茄|起点|QQ阅读).*$/, '').trim()
  useEffect(() => { fmGet('/api/v2/groups').then((r) => setSendGroups((r.items || []).filter((g: any) => g.platform === 'qq' && g.in_group))).catch(() => {}) }, [])
  const sendToGroup = async () => {
    if (!reader || !sendGid) return toast.error('先选要发到的群')
    const gname = sendGroups.find((g) => String(g.group_id) === sendGid)?.name || sendGid
    if (!(await confirmAsk(`发到「${gname}」？`, `将以 FM 身份把《${cleanTitle(reader.title)}》前 800 字发到该群。`))) return
    try {
      const text = `【${cleanTitle(reader.title)}】\n${String(reader.content || reader.text || '').slice(0, 800)}`
      const r: any = await fmPost('/api/v2/actions/run', { name: 'send_message', chat_id: sendGid, kind: 'group', text })
      if (r?.ok === false) throw new Error(r.error || '发送失败')
      toast.success(`已发到「${gname}」`)
    } catch (e: any) { toast.error('发送失败：' + e.message) }
  }
  const toggleFav = (a: any) => {
    const id = String(a.id || a.text_id || '')
    if (!id) return
    setFavs((prev) => {
      const next = prev.some((x) => String(x.id) === id) ? prev.filter((x) => String(x.id) !== id)
        : [{ id, title: a.title || a.name || id, char_count: a.char_count, difficulty: a.difficulty, at: Date.now() }, ...prev].slice(0, 100)
      try { localStorage.setItem('fm-library-favs', JSON.stringify(next)) } catch {}
      toast.success(next.some((x) => String(x.id) === id) ? '已收藏' : '已取消收藏')
      return next
    })
  }
  const limit = 20

  const loadLib = useCallback(async (kw: string, off: number) => {
    setLibLoading(true)
    const qs = new URLSearchParams({ limit: String(limit), offset: String(off) })
    if (kw.trim()) qs.set('q', kw.trim())
    if (difficulty) qs.set('difficulty', difficulty)
    if (category) qs.set('category', category)
    try {
      const r = await fmGet('/api/v2/library?' + qs.toString(), 30000)
      setLibRes(r); setLibErr('')
    } catch (e: any) { setLibErr(e.message) } finally { setLibLoading(false) }
  }, [difficulty, category])

  useEffect(() => {
    loadLib(q, offset)
  }, [offset]) // eslint-disable-line react-hooks/exhaustive-deps

  useEffect(() => {
    fmGet('/api/v2/contests').then((r) => { setContestRes(r); setContestErr('') }).catch((e: any) => setContestErr(e.message))
  }, [])

  const openArticle = async (id: string) => {
    try {
      const r: any = await fmGet('/api/v2/library/text?id=' + encodeURIComponent(id))
      const item = r?.item || r
      setReader(item)
      setRecentOpened((prev) => {
        const next = [{ id, title: item?.title || id, at: Date.now() }, ...prev.filter((x) => String(x.id) !== id)].slice(0, 20)
        try { localStorage.setItem('fm-library-recent', JSON.stringify(next)) } catch {}
        return next
      })
    } catch (e: any) { toast.error('读取失败：' + e.message) }
  }

  const copyText = async (txt?: string) => {
    if (!txt) return
    if (await copyTextUtil(txt)) toast.success('已复制正文')
    else toast.error('复制失败，请手动选中复制')
  }

  const openTodayContest = async (t: any) => {
    setTodayLoading(true)
    setTodayDetail({ title: t.label || t.group_name || t.contest })
    try {
      const qs = new URLSearchParams({
        contest: String(t.contest || ''),
        label: String(t.label || ''),
        group_id: String(t.group_id || ''),
        group_name: String(t.group_name || ''),
      })
      const r: any = await fmGet('/api/v2/contest/today_detail?' + qs.toString())
      setTodayDetail(r)
    } catch (e: any) {
      setTodayDetail({ available: false, title: t.label || t.contest, reason: '读取失败：' + e.message, scores: [] })
    } finally {
      setTodayLoading(false)
    }
  }

  const libs: any[] = libRes.items || libRes.articles || []
  const libTotal = Number(libRes.total || libs.length || 0)
  const contests: any[] = contestRes.list || contestRes.contests?.items || contestRes.items || []
  const todayItems: any[] = contestRes.today_items || []

  return (
    <div className='space-y-6'>
      <PageHeader
        title='文库与赛文'
        desc={`全库收录 ${fmtNum(libTotal)} 篇跟打文章 · 今日 ${todayItems.length} 个活跃赛文频道`}
        actions={
          <div className='flex w-full min-w-0 gap-2 sm:w-auto'>
            <Input value={q} onChange={(e) => setQ(e.target.value)}
              onKeyDown={(e) => { if (e.key === 'Enter') { setOffset(0); loadLib(q, 0) } if (e.key === 'Escape') { setQ(''); setOffset(0); loadLib('', 0) } }}
              placeholder='搜标题 / 来源…' className='h-9 min-w-0 flex-1 sm:w-56 sm:flex-none' />
            <select value={difficulty} onChange={(e) => { setDifficulty(e.target.value); setOffset(0) }} aria-label='难度筛选' className='h-9 rounded-md border bg-background px-2 text-sm'>
              <option value=''>全部难度</option>
              {['淼', '水', '易', '普', '难', '虐'].map((d) => <option key={d} value={d}>{d}</option>)}
            </select>
            <select value={category} onChange={(e) => { setCategory(e.target.value); setOffset(0) }} aria-label='来源筛选' className='h-9 rounded-md border bg-background px-2 text-sm'>
              <option value=''>全部来源</option>
              <option value='fanqie'>番茄</option>
              <option value='qidian'>起点网文</option>
              <option value='wikisource'>维基文库</option>
              <option value='fm_texts'>FM 文库</option>
            </select>
            {q && <Button size='sm' variant='ghost' onClick={() => { setQ(''); setOffset(0); loadLib('', 0) }}>清除</Button>}
            <Button size='sm' disabled={libLoading} onClick={() => { setOffset(0); loadLib(q, 0) }}>{libLoading ? '搜索中…' : '搜索'}</Button>
          </div>
        }
      />

      <div className='grid gap-4 sm:grid-cols-2 lg:grid-cols-4'>
        {[
          { k: '进行中跟打会话', v: libRes.stats?.active_sessions ?? '—', s: '2 小时内有活动的真会话' },
          { k: '今日赛文', v: `${todayItems.length} 场`, s: `今日成绩 ${fmtNum(contestRes.summary?.today_scores ?? todayItems.reduce((a: number, t: any) => a + (t.count || 0), 0))} 条` },
          { k: '赛文累计', v: fmtNum(contestRes.summary?.total_scores ?? contests.reduce((a: number, c: any) => a + (c.scores || 0), 0)), s: `参与 ${fmtNum(contestRes.summary?.total_users ?? contests.reduce((a: number, c: any) => a + (c.users || 0), 0))} 人次 · ${contests.length} 频道` },
          { k: '我的收藏', v: favs.length, s: '本机保存，点星标增删' },
        ].map((it) => (
          <Card key={it.k}><CardHeader className='pb-2'><CardTitle className='text-sm font-medium text-muted-foreground'>{it.k}</CardTitle></CardHeader>
            <CardContent><div className='text-2xl font-bold tabular-nums'>{it.v}</div><p className='mt-1 text-xs text-muted-foreground'>{it.s}</p></CardContent></Card>
        ))}
      </div>
      {(favs.length > 0 || recentOpened.length > 0) ? (
        <Card>
          <CardHeader className='flex flex-row items-center justify-between pb-2'>
            <CardTitle className='text-base'>收藏与最近打开</CardTitle>
            <Button size='sm' variant={onlyFavs ? 'default' : 'outline'} className='h-7 text-xs' onClick={() => setOnlyFavs(!onlyFavs)}>{onlyFavs ? '显示全部' : '只看收藏'}</Button>
          </CardHeader>
          <CardContent className='grid gap-x-6 sm:grid-cols-2'>
            <div>
              <div className='pb-1 text-xs font-medium text-muted-foreground'>收藏（{favs.length}）</div>
              <div className='divide-y'>
                {favs.slice(0, 6).map((a: any) => (
                  <div key={a.id} className='flex cursor-pointer items-center justify-between gap-3 rounded-md px-2 py-1.5 hover:bg-muted/40' onClick={() => openArticle(String(a.id))}>
                    <span className='min-w-0 truncate text-sm'>{cleanTitle(a.title)}</span>
                    <button type='button' aria-label='取消收藏' onClick={(e) => { e.stopPropagation(); toggleFav(a) }}><Star className='size-4 fill-amber-400 text-amber-400' /></button>
                  </div>))}
                {!favs.length && <div className='py-1.5 text-xs text-muted-foreground'>暂无收藏，点文章旁星标收藏</div>}
              </div>
            </div>
            <div>
              <div className='pb-1 text-xs font-medium text-muted-foreground'>最近打开</div>
              <div className='divide-y'>
                {recentOpened.slice(0, 6).map((a: any) => (
                  <div key={a.id} className='flex cursor-pointer items-center justify-between gap-3 rounded-md px-2 py-1.5 hover:bg-muted/40' onClick={() => openArticle(String(a.id))}>
                    <span className='min-w-0 truncate text-sm'>{cleanTitle(a.title)}</span>
                    <span className='shrink-0 text-xs text-muted-foreground'>{relTime(a.at / 1000)}</span>
                  </div>))}
                {!recentOpened.length && <div className='py-1.5 text-xs text-muted-foreground'>暂无打开记录</div>}
              </div>
            </div>
          </CardContent>
        </Card>
      ) : null}
      <div className='grid gap-4 lg:grid-cols-2'>
        <Card className='flex flex-col'>
          <CardHeader className='flex flex-row items-center justify-between pb-3'>
            <CardTitle className='text-base'>跟打文库</CardTitle>
            <Badge variant='secondary' className='font-mono'>共 {fmtNum(libTotal)} 篇</Badge>
          </CardHeader>
          <CardContent className='flex flex-1 flex-col justify-between gap-4'>
            <div className='divide-y'>
              {libLoading && <div className='py-8 text-center text-sm text-muted-foreground'>文库加载中…（全库检索可能需要几秒）</div>}
              {!libLoading && libErr && <ErrorState message={'文库加载失败：' + libErr} onRetry={() => loadLib(q, offset)} />}
              {!libLoading && !libErr && (onlyFavs ? libs.filter((a) => favs.some((f) => String(f.id) === String(a.id))) : libs).map((a) => (
                <div key={a.id} role='button' tabIndex={0} onClick={() => openArticle(String(a.id))} onKeyDown={(e) => { if (e.key === 'Enter') openArticle(String(a.id)) }}
                  className='flex cursor-pointer items-center justify-between gap-3 rounded-md px-2 py-2.5 hover:bg-muted/40 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring'>
                  <div className='min-w-0'>
                    <div className='truncate text-sm font-medium'>{cleanTitle(a.title || a.name)}</div>
                    <div className='mt-0.5 flex flex-wrap items-center gap-1.5 text-xs text-muted-foreground'>
                      <span>{fmtNum(a.char_count ?? a.length ?? a.chars)} 字</span>
                      <span>·</span>
                      <span>难度 {a.difficulty || '—'}{a.difficulty_score ? ` (${a.difficulty_score})` : ''}</span>
                      {a.primary_genre && <><span>·</span><span>{a.primary_genre}</span></>}
                      {a.form && <><span>·</span><span>{a.form}</span></>}
                      {a.category && <><span>·</span><span>{{ fanqie: '番茄', qidian: '起点', wikisource: '维基文库', fm_texts: 'FM文库' }[a.category as string] || a.category}</span></>}
                    </div>
                  </div>
                  <span className='flex shrink-0 items-center gap-2'>
                    <button type='button' aria-label={favs.some((f) => String(f.id) === String(a.id)) ? '取消收藏' : '收藏'} title='收藏'
                      onClick={(e) => { e.stopPropagation(); toggleFav(a) }}>
                      <Star className={favs.some((f) => String(f.id) === String(a.id)) ? 'size-4 fill-amber-400 text-amber-400' : 'size-4 text-muted-foreground'} />
                    </button>
                    <Badge variant='outline'>阅读</Badge>
                  </span>
                </div>
              ))}
              {!libLoading && !libErr && !libs.length && <Empty>{q ? `没有匹配「${q}」的文章` : '暂无文库'}</Empty>}
            </div>
            <div className='flex items-center justify-between border-t pt-3'>
              <Button variant='outline' size='sm' disabled={offset <= 0} onClick={() => setOffset((o) => Math.max(0, o - limit))}>上一页</Button>
              <span className='font-mono text-xs text-muted-foreground'>第 {Math.floor(offset / limit) + 1} / {Math.max(1, Math.ceil(libTotal / limit))} 页 · 共 {fmtNum(libTotal)} 篇</span>
              <Button variant='outline' size='sm' disabled={!libRes.has_more && libs.length < limit} onClick={() => setOffset((o) => o + limit)}>下一页</Button>
            </div>
          </CardContent>
        </Card>

        <div className='space-y-4'>
          <Card>
            <CardHeader className='flex flex-row items-center justify-between pb-3'>
              <CardTitle className='text-base'>最近发文 · 今日实时赛文</CardTitle>
              <Badge variant='outline' className='font-mono'>{todayItems.length} 场</Badge>
            </CardHeader>
            <CardContent className='divide-y'>
              {todayItems.slice(0, 8).map((t, i) => (
                <div key={`${t.contest}-${t.group_id}-${i}`} onClick={() => openTodayContest(t)}
                  className='flex cursor-pointer items-center justify-between gap-3 rounded-md px-2 py-2 hover:bg-muted/40'>
                  <div className='min-w-0'>
                    <div className='truncate text-sm font-medium'>{t.label || t.group_name || t.contest}</div>
                    <div className='text-xs text-muted-foreground'>{t.group_name || t.scope || ''}{t.group_id ? ` · ${t.group_id}` : ''}</div>
                  </div>
                  <Badge className='shrink-0 font-mono'>今日 {fmtNum(t.count)} 条</Badge>
                </div>
              ))}
              {contestErr ? <ErrorState message={'赛文加载失败：' + contestErr} /> : !todayItems.length && <Empty>今日暂无赛文成绩</Empty>}
            </CardContent>
          </Card>

          <Card>
            <CardHeader className='flex flex-row items-center justify-between pb-3'>
              <CardTitle className='text-base'>赛文频道总览</CardTitle>
              <span className='text-xs text-muted-foreground'>点击查看分群统计</span>
            </CardHeader>
            <CardContent className='divide-y'>
              {contests.map((c, i) => (
                <div key={c.key || c.id || i} onClick={() => setContestDetail(c)}
                  className='flex cursor-pointer items-center justify-between gap-3 rounded-md px-2 py-2.5 hover:bg-muted/40'>
                  <div className='min-w-0'>
                    <div className='truncate text-sm font-medium'>{c.name || c.title || '赛文'}</div>
                    <div className='text-xs text-muted-foreground'>
                      成绩 {fmtNum(c.scores)} · {fmtNum(c.users)} 人 · {c.group_count || 0} 群
                    </div>
                  </div>
                  <Badge variant='secondary' className='shrink-0 font-mono'>{c.last_score_date || c.date || ''}</Badge>
                </div>
              ))}
              {!contestErr && !contests.length && <Empty>暂无赛文</Empty>}
            </CardContent>
          </Card>
        </div>
      </div>

      <Sheet open={!!reader} onOpenChange={(o) => { if (!o) setReader(null) }}>
        <SheetContent className='w-full sm:max-w-xl'>
          <SheetHeader>
            <div className='flex items-start justify-between gap-2 pr-6'>
              <div className='min-w-0'>
                <SheetTitle>{cleanTitle(reader?.title) || '正文'}</SheetTitle>
                <SheetDescription>
                  {reader?.char_count ? `${reader.char_count} 字` : ''}
                  {reader?.difficulty ? ` · 难度 ${reader.difficulty}` : ''}
                  {reader?.primary_genre ? ` · ${reader.primary_genre}` : ''}
                </SheetDescription>
              </div>
              <span className='flex gap-1.5'>
                <Button variant='outline' size='sm' onClick={() => toggleFav(reader)}><Star className={favs.some((f) => String(f.id) === String(reader?.id || reader?.text_id)) ? 'mr-1.5 size-3.5 fill-amber-400 text-amber-400' : 'mr-1.5 size-3.5'} />收藏</Button>
                <Button variant='outline' size='sm' onClick={() => copyText(reader?.content || reader?.text)}><Copy className='mr-1.5 size-3.5' />复制全文</Button>
                <select value={sendGid} onChange={(e) => setSendGid(e.target.value)} aria-label='选择发送群' className='h-9 rounded-md border bg-background px-2 text-sm'>
                  <option value=''>选群…</option>
                  {sendGroups.map((g) => <option key={g.group_id} value={g.group_id}>{g.name || g.group_id}</option>)}
                </select>
                <Button size='sm' onClick={sendToGroup}>发到群</Button>
              </span>
            </div>
          </SheetHeader>
          <div className='mt-4 overflow-y-auto whitespace-pre-wrap px-4 pb-6 text-sm leading-7'>{reader?.content || reader?.text || ''}</div>
        </SheetContent>
      </Sheet>

      <Sheet open={!!contestDetail} onOpenChange={(o) => { if (!o) setContestDetail(null) }}>
        <SheetContent>
          <SheetHeader>
            <SheetTitle>{contestDetail?.name || '赛文详情'}</SheetTitle>
            <SheetDescription>
              {contestDetail?.first_score_date || ''} 至 {contestDetail?.last_score_date || ''}
            </SheetDescription>
          </SheetHeader>
          <div className='mt-4 space-y-4 overflow-y-auto px-4 pb-6'>
            <div className='grid grid-cols-3 gap-2 text-xs'>
              <div className='rounded-lg border p-3'><div className='text-muted-foreground'>总成绩</div><div className='mt-1 text-sm font-bold'>{fmtNum(contestDetail?.scores)}</div></div>
              <div className='rounded-lg border p-3'><div className='text-muted-foreground'>参与人数</div><div className='mt-1 text-sm font-bold'>{fmtNum(contestDetail?.users)}</div></div>
              <div className='rounded-lg border p-3'><div className='text-muted-foreground'>覆盖群数</div><div className='mt-1 text-sm font-bold'>{contestDetail?.group_count || 0}</div></div>
            </div>
            <div className='space-y-1.5'>
              <div className='text-xs font-medium text-muted-foreground'>各群参与分布</div>
              <div className='divide-y rounded-lg border px-3'>
                {(contestDetail?.groups || []).map((g: any) => (
                  <div key={g.group_id} className='flex items-center justify-between gap-2 py-2.5 text-xs'>
                    <div className='min-w-0'>
                      <div className='truncate font-medium'>{g.group_name || g.group_id}</div>
                      <div className='font-mono text-[11px] text-muted-foreground'>{g.group_id} · {g.last_score_date || ''}</div>
                    </div>
                    <span className='shrink-0 font-mono font-semibold'>{fmtNum(g.scores)} 条 / {fmtNum(g.users)} 人</span>
                  </div>
                ))}
                {!(contestDetail?.groups || []).length && <Empty>暂无分群数据</Empty>}
              </div>
            </div>
          </div>
        </SheetContent>
      </Sheet>

      <Sheet open={!!todayDetail} onOpenChange={(o) => { if (!o) setTodayDetail(null) }}>
        <SheetContent className='w-full sm:max-w-xl'>
          <SheetHeader>
            <div className='flex items-start justify-between gap-2 pr-6'>
              <div className='min-w-0'>
                <SheetTitle>{todayDetail?.title || '今日赛文'}</SheetTitle>
                <SheetDescription>
                  {todayDetail?.competition_date || ''}
                  {todayDetail?.source_group ? ` · ${todayDetail.source_group}` : ''}
                  {todayDetail?.char_count ? ` · ${todayDetail.char_count} 字` : ''}
                </SheetDescription>
              </div>
              {todayDetail?.available && todayDetail?.content && (
                <Button variant='outline' size='sm' onClick={() => copyText(todayDetail.content)}><Copy className='mr-1.5 size-3.5' />复制赛文</Button>
              )}
            </div>
          </SheetHeader>
          <div className='mt-4 space-y-5 overflow-y-auto px-4 pb-6'>
            {todayLoading ? <Empty>正在获取赛文与成绩…</Empty> : (
              <>
                {todayDetail?.available ? (
                  <div className='whitespace-pre-wrap rounded-lg border bg-muted/20 p-4 text-sm leading-7'>{todayDetail.content}</div>
                ) : (
                  <div className='rounded-lg border border-amber-500/40 bg-amber-500/10 p-3.5 text-sm leading-relaxed'>
                    {todayDetail?.reason || '未获取到该赛文的正文内容。'}
                  </div>
                )}
                <div className='space-y-2'>
                  <div className='text-xs font-medium text-muted-foreground'>今日成绩榜（前 {(todayDetail?.scores || []).length} 名）</div>
                  <div className='divide-y rounded-lg border px-3'>
                    {(todayDetail?.scores || []).map((s: any, idx: number) => (
                      <div key={`${s.user_id}-${idx}`} className='flex items-center justify-between gap-3 py-2 text-xs'>
                        <div className='flex items-center gap-2.5 min-w-0'>
                          <span className='w-5 text-center font-mono font-bold text-muted-foreground'>{idx + 1}</span>
                          <QQAvatar id={s.user_id} name={s.user_name} className='size-7' />
                          <div className='min-w-0'>
                            <div className='truncate font-medium'>{s.user_name || s.user_id}</div>
                            <div className='text-[11px] text-muted-foreground'>键准 {s.accuracy}% · 击键 {s.keystroke}{s.group_name ? ` · ${s.group_name}` : ''}</div>
                          </div>
                        </div>
                        <span className='shrink-0 font-mono text-sm font-semibold'>{s.speed} 字/分</span>
                      </div>
                    ))}
                    {!(todayDetail?.scores || []).length && <Empty>暂无今日成绩</Empty>}
                  </div>
                </div>
              </>
            )}
          </div>
        </SheetContent>
      </Sheet>
    </div>
  )
}

/* ── 11. 跟打与番茄 ── */
export function TypingPage() {
  const [days, setDays] = useState(7)
  const [metric, setMetric] = useState<'avg_speed' | 'best_speed' | 'records'>('avg_speed')
  const [gid, setGid] = useState('')
  const [groups, setGroups] = useState<any[]>([])
  const [lb, setLb] = useState<any>({})
  const [memberProfile, setMemberProfile] = useState<any>(null)

  const [novelQ, setNovelQ] = useState('')
  const [novelOffset, setNovelOffset] = useState(0)
  const [novelsRes, setNovelsRes] = useState<any>({ items: [], total: 0, books: 0, chapters: 0, has_more: false })
  const [book, setBook] = useState<any>(null)
  const [chapterQ, setChapterQ] = useState('')
  const [chapterText, setChapterText] = useState<any>(null)
  const [lbErr, setLbErr] = useState('')
  const [novelLoading, setNovelLoading] = useState(true)
  const [novelErr, setNovelErr] = useState('')
  const [chapterBusy, setChapterBusy] = useState(false)
  const novelLimit = 12

  useEffect(() => {
    fmGet('/api/v2/groups').then((r) => setGroups((r.items || r.groups || []).filter((g: any) => g.platform === 'qq' && g.in_group))).catch(() => {})
  }, [])

  useEffect(() => {
    const qs = new URLSearchParams({ days: String(days), limit: '25', metric })
    if (gid) qs.set('group_id', gid)
    fmGet('/api/v2/members/leaderboard?' + qs.toString()).then((r) => { setLb(r); setLbErr('') }).catch((e: any) => setLbErr(e.message))
  }, [days, metric, gid])

  const loadNovels = useCallback(async (kw: string, off: number) => {
    const qs = new URLSearchParams({ limit: String(novelLimit), offset: String(off) })
    if (kw.trim()) qs.set('q', kw.trim())
    setNovelLoading(true)
    try {
      const r = await fmGet('/api/v2/novels?' + qs.toString(), 30000)
      setNovelsRes(r); setNovelErr('')
    } catch (e: any) { setNovelErr(e.message) } finally { setNovelLoading(false) }
  }, [])

  useEffect(() => {
    loadNovels(novelQ, novelOffset)
  }, [novelOffset]) // eslint-disable-line react-hooks/exhaustive-deps

  const openBook = async (id: string) => {
    setChapterQ('')
    setChapterText(null)
    try { const r: any = await fmGet('/api/v2/novel?id=' + encodeURIComponent(id) + '&offset=0&limit=200', 30000); setBook({ ...r, _id: id }) }
    catch (e: any) { toast.error('读取失败：' + e.message) }
  }

  const openChapter = async (ch: any) => {
    const title = String(ch?.title || '').trim()
    if (!title) return
    try {
      const r: any = await fmGet('/api/v2/library?limit=5&q=' + encodeURIComponent(title))
      const hit = (r.items || []).find((x: any) => String(x.title || '').includes(title)) || (r.items || [])[0]
      if (!hit || !String(hit.title || '').includes(title.split('·').pop() || title)) {
        toast.info('该章节暂未入库全文正文')
        return
      }
      const txt: any = await fmGet('/api/v2/library/text?id=' + encodeURIComponent(String(hit.id)))
      setChapterText(txt?.item || txt)
    } catch (e: any) {
      toast.error('读取章节失败：' + e.message)
    }
  }

  const openMember = async (uid: string) => {
    if (!uid) return
    try { setMemberProfile({ ...(await fmGet('/api/v2/members/profile?user_id=' + encodeURIComponent(uid))), _uid: uid }) }
    catch (e: any) { toast.error('读取档案失败：' + e.message) }
  }

  const copyChapter = async (txt?: string) => {
    if (!txt) return
    if (await copyTextUtil(txt)) toast.success('已复制正文')
    else toast.error('复制失败')
  }

  const novels: any[] = novelsRes.items || novelsRes.novels || []
  const novelTotal = Number(novelsRes.total || novelsRes.books || novels.length || 0)
  const bookChapters = (book?.chapters || []).filter((ch: any) => !chapterQ.trim() || String(ch.title || '').toLowerCase().includes(chapterQ.toLowerCase()))

  return (
    <div className='space-y-6'>
      <PageHeader
        title='跟打与番茄'
        desc={`近 ${days} 天打字排行 · 书架收录 ${fmtNum(novelsRes.books || novelTotal)} 本 / ${fmtNum(novelsRes.chapters || 0)} 章`}
        actions={
          <div className='flex flex-wrap items-center gap-2'>
            <div className='inline-flex rounded-lg bg-muted p-1'>
              {[{ d: 1, l: '今日' }, { d: 7, l: '7 天' }, { d: 30, l: '30 天' }].map((it) => (
                <button key={it.d} type='button' onClick={() => setDays(it.d)}
                  className={cn('rounded-md px-2.5 py-1 text-xs font-medium transition-colors',
                    days === it.d ? 'bg-background text-foreground shadow-xs' : 'text-muted-foreground hover:text-foreground')}>
                  {it.l}
                </button>
              ))}
            </div>
            <select value={gid} onChange={(e) => setGid(e.target.value)} className='h-8 rounded-md border bg-background px-2.5 text-xs'>
              <option value=''>全部群</option>
              {groups.map((g) => <option key={g.group_id} value={g.group_id}>{g.name || g.group_id}</option>)}
            </select>
          </div>
        }
      />

      <div className='grid gap-4 sm:grid-cols-2 lg:grid-cols-4'>
        {[
          { k: '参与人数', v: fmtNum(lb.users || 0), s: `近 ${days} 天活跃` },
          { k: '成绩条数', v: fmtNum(lb.records || 0), s: '累计有效记录' },
          { k: '全群均速', v: lb.avg_speed ? Number(lb.avg_speed).toFixed(1) : '—', s: '字 / 分钟' },
          { k: '最高极速', v: lb.best_speed ? Number(lb.best_speed).toFixed(1) : '—', s: `平均键准 ${lb.avg_accuracy ? Number(lb.avg_accuracy).toFixed(1) + '%' : '—'}` },
        ].map((it) => (
          <Card key={it.k}><CardHeader className='pb-2'><CardTitle className='text-sm font-medium text-muted-foreground'>{it.k}</CardTitle></CardHeader>
            <CardContent><div className='text-2xl font-bold tabular-nums'>{it.v}</div><p className='mt-1 text-xs text-muted-foreground'>{it.s}</p></CardContent></Card>
        ))}
      </div>

      <div className='grid gap-4 lg:grid-cols-2'>
        <Card>
          <CardHeader className='flex flex-row flex-wrap items-center justify-between gap-2 pb-3'>
            <CardTitle className='text-base'>近 {days} 天排行榜</CardTitle>
            <div className='inline-flex rounded-lg bg-muted p-1'>
              {[
                { m: 'avg_speed' as const, l: '均速' },
                { m: 'best_speed' as const, l: '极速' },
                { m: 'records' as const, l: '次数' },
              ].map((it) => (
                <button key={it.m} type='button' onClick={() => setMetric(it.m)}
                  className={cn('rounded-md px-2.5 py-1 text-xs font-medium transition-colors',
                    metric === it.m ? 'bg-background text-foreground shadow-xs' : 'text-muted-foreground hover:text-foreground')}>
                  {it.l}
                </button>
              ))}
            </div>
          </CardHeader>
          <CardContent className='divide-y'>
            {(lb.items || []).map((r: any, i: number) => (
              <div key={r.user_id || i} onClick={() => openMember(String(r.user_id || ''))}
                className='flex cursor-pointer items-center gap-3 rounded-md px-2 py-2.5 hover:bg-muted/40'>
                <span className={cn('flex size-6 shrink-0 items-center justify-center rounded-md text-xs font-bold', i < 3 ? 'bg-primary text-primary-foreground' : 'bg-muted text-muted-foreground')}>{r.rank || i + 1}</span>
                <QQAvatar id={r.user_id} name={r.user_name} />
                <div className='min-w-0 flex-1'>
                  <div className='truncate text-sm font-medium'>{r.user_name || r.user_id}</div>
                  <div className='text-xs text-muted-foreground'>均速 {Number(r.avg_speed || 0).toFixed(1)} · 极速 {Number(r.best_speed || 0).toFixed(1)} · 键准 {Number(r.avg_accuracy || 0).toFixed(1)}% · {r.count || r.records || 0} 次</div>
                </div>
                <span className='shrink-0 font-mono text-sm font-semibold'>
                  {metric === 'records'
                    ? `${fmtNum(r.records || r.count || 0)} 次`
                    : `${Number(metric === 'best_speed' ? (r.best_speed || 0) : (r.avg_speed || 0)).toFixed(1)} 字/分`}
                </span>
              </div>
            ))}
            {!(lb.items || []).length && <Empty>暂无排行数据</Empty>}
          </CardContent>
        </Card>

        <Card className='flex flex-col'>
          <CardHeader className='flex flex-row flex-wrap items-center justify-between gap-2 pb-3'>
            <div className='flex items-center gap-2'>
              <CardTitle className='text-base'>番茄阅读书架</CardTitle>
              <Badge variant='secondary' className='font-mono'>{fmtNum(novelTotal)} 本</Badge>
            </div>
            <div className='flex gap-1.5'>
              <Input value={novelQ} onChange={(e) => setNovelQ(e.target.value)}
                onKeyDown={(e) => { if (e.key === 'Enter') { setNovelOffset(0); loadNovels(novelQ, 0) } if (e.key === 'Escape') { setNovelQ(''); setNovelOffset(0); loadNovels('', 0) } }}
                placeholder='搜书名 / 作者…' className='h-8 w-full min-w-0 text-xs sm:w-40' />
              <Button size='sm' variant='outline' className='h-8 px-2.5 text-xs' onClick={() => { setNovelOffset(0); loadNovels(novelQ, 0) }}>搜索</Button>
            </div>
          </CardHeader>
          <CardContent className='flex flex-1 flex-col justify-between gap-4'>
            <div className='divide-y'>
              {novels.map((n, i) => (
                <div key={n.id || i} onClick={() => openBook(String(n.id || n.book_id || n.title))}
                  className='flex cursor-pointer items-center justify-between gap-3 rounded-md px-2 py-2.5 hover:bg-muted/40'>
                  <div className='min-w-0'>
                    <div className='truncate text-sm font-medium'>{n.title || n.name}</div>
                    <div className='text-xs text-muted-foreground'>
                      {n.author || '番茄小说'} · {n.total_chapters || n.chapters || 0} 章{n.word_count ? ` · ${(n.word_count / 10000).toFixed(1)} 万字` : ''}
                    </div>
                  </div>
                  <Badge variant='outline'>目录</Badge>
                </div>
              ))}
              {novelLoading ? <div className='py-6 text-center text-sm text-muted-foreground'>书架加载中…</div>
                : novelErr ? <ErrorState message={'书架加载失败：' + novelErr} onRetry={() => loadNovels(novelQ, novelOffset)} />
                : !novels.length && <Empty>{novelQ ? `没有匹配「${novelQ}」的小说` : '暂无小说记录'}</Empty>}
            </div>
            <div className='flex items-center justify-between border-t pt-3'>
              <Button variant='outline' size='sm' disabled={novelOffset <= 0} onClick={() => setNovelOffset((o) => Math.max(0, o - novelLimit))}>上一页</Button>
              <span className='font-mono text-xs text-muted-foreground'>第 {Math.floor(novelOffset / novelLimit) + 1} / {Math.max(1, Math.ceil(novelTotal / novelLimit))} 页 · 共 {fmtNum(novelTotal)} 本</span>
              <Button variant='outline' size='sm' disabled={!novelsRes.has_more && novels.length < novelLimit} onClick={() => setNovelOffset((o) => o + novelLimit)}>下一页</Button>
            </div>
          </CardContent>
        </Card>
      </div>

      <Sheet open={!!book} onOpenChange={(o) => { if (!o) { setBook(null); setChapterText(null) } }}>
        <SheetContent className='w-full sm:max-w-xl'>
          <SheetHeader>
            <div className='flex items-start justify-between gap-2 pr-6'>
              <div className='min-w-0'>
                <SheetTitle>{chapterText ? (chapterText.title || '章节正文') : (book?.book?.title || book?.title || '小说')}</SheetTitle>
                <SheetDescription>
                  {chapterText
                    ? `${chapterText.char_count || ''} 字`
                    : (book?.book?.author ? `${book.book.author} · 共 ${book.book.total_chapters || book.total_chapters || 0} 章` : (book?.chapter_title || ''))}
                </SheetDescription>
              </div>
              {chapterText && (
                <div className='flex gap-1.5'>
                  <Button variant='outline' size='sm' onClick={() => setChapterText(null)}>返回目录</Button>
                  <Button variant='outline' size='sm' onClick={() => copyChapter(chapterText.content || chapterText.text)}><Copy className='mr-1 size-3.5' />复制</Button>
                </div>
              )}
            </div>
          </SheetHeader>
          <div className='mt-4 flex flex-1 flex-col gap-3 overflow-y-auto px-4 pb-6'>
            {chapterText ? (
              <div className='whitespace-pre-wrap text-sm leading-7'>{chapterText.content || chapterText.text || '暂无正文'}</div>
            ) : book?.content || book?.text ? (
              <div className='whitespace-pre-wrap text-sm leading-7'>{book.content || book.text}</div>
            ) : (book?.chapters || []).length ? (
              <>
                <Input value={chapterQ} onChange={(e) => setChapterQ(e.target.value)} onKeyDown={(e) => { if (e.key === 'Escape') setChapterQ('') }} placeholder='筛选章节…' className='h-8 text-xs' />
                {(book.chapters_truncated || book.truncated || (book.total_chapters || book.total || 0) > (book.chapters || []).length) && (
                  <div className='rounded-lg border border-amber-500/30 bg-amber-500/5 px-3 py-2 text-xs text-amber-700 dark:text-amber-400'>
                    目录已截断：已加载 {(book.chapters || []).length} / {fmtNum(book.total_chapters || book.total || 0)} 章，筛选只在已加载范围内。
                    <Button size='sm' variant='outline' className='ml-2 h-7 text-xs' disabled={chapterBusy} onClick={async () => {
                      if (!book._id || chapterBusy) return
                      setChapterBusy(true)
                      try {
                        const off = (book.chapters || []).length
                        const r: any = await fmGet(`/api/v2/novel?id=${encodeURIComponent(book._id)}&offset=${off}&limit=500`, 30000)
                        setBook((b: any) => ({ ...b, ...r, _id: b._id, chapters: [...(b.chapters || []), ...(r.chapters || [])] }))
                        toast.success(`已加载到 ${off + (r.chapters || []).length} 章`)
                      } catch (e: any) { toast.error('加载更多章节失败：' + e.message) } finally { setChapterBusy(false) }
                    }}>{chapterBusy ? '加载中…' : '加载更多章节'}</Button>
                  </div>
                )}
                <div className='divide-y'>
                  {bookChapters.map((ch: any, i: number) => (
                    <div key={ch.chapter_index || i} onClick={() => openChapter(ch)}
                      className='flex cursor-pointer items-center justify-between gap-3 rounded-md px-2 py-2 text-sm hover:bg-muted/40'>
                      <span className='truncate'>{ch.title}</span>
                      <span className='shrink-0 font-mono text-xs text-muted-foreground'>{fmtNum(ch.word_count)} 字</span>
                    </div>
                  ))}
                </div>
              </>
            ) : <Empty>暂无章节目录</Empty>}
          </div>
        </SheetContent>
      </Sheet>

      <Sheet open={!!memberProfile} onOpenChange={(o) => { if (!o) setMemberProfile(null) }}>
        <SheetContent className='w-full sm:max-w-lg'>
          <SheetHeader>
            <SheetTitle className='flex items-center gap-2'>
              <QQAvatar id={memberProfile?._uid} name={(memberProfile?.aliases && memberProfile.aliases[0]) || memberProfile?.name} />
              {(memberProfile?.aliases && memberProfile.aliases[0]) || memberProfile?.name || memberProfile?._uid}
            </SheetTitle>
            <SheetDescription className='font-mono'>QQ {memberProfile?._uid}</SheetDescription>
          </SheetHeader>
          <div className='mt-4 space-y-4 overflow-y-auto px-4 pb-6'>
            <div className='grid grid-cols-2 gap-3 text-xs'>
              <div className='rounded-lg border p-3'><div className='text-muted-foreground'>发言次数</div><div className='mt-1 text-base font-bold'>{fmtNum(memberProfile?.messages ?? memberProfile?.message_count)}</div></div>
              <div className='rounded-lg border p-3'><div className='text-muted-foreground'>活跃群数</div><div className='mt-1 text-base font-bold'>{fmtNum(memberProfile?.per_group ? memberProfile.per_group.length : 0)}</div></div>
            </div>
            <Button size='sm' variant='outline' className='w-full' onClick={() => jumpPrivateChat(String(memberProfile?._uid || ''))}>
              <MessageCircle className='mr-1.5 size-3.5' />进私聊
            </Button>
            <div className='space-y-1.5'>
              <div className='text-xs font-medium text-muted-foreground'>发言趋势（近30天）</div>
              <TrendChart trend={memberProfile?.trend} />
            </div>
            <div className='space-y-1.5'>
              <div className='text-xs font-medium text-muted-foreground'>各群发言量</div>
              <PerGroupBars rows={memberProfile?.per_group} resolve={(_id, fb) => fb || String(_id)} />
            </div>
          </div>
        </SheetContent>
      </Sheet>
    </div>
  )
}

/* ── 12. 群友档案 ── */
export function MembersPage() {
  const [members, setMembers] = useState<any[]>([])
  const [groupMap, setGroupMap] = useState<Record<string, string>>({})
  const [q, setQ] = useState('')
  const [sortBy, setSortBy] = useState<'messages' | 'recent'>('messages')
  const [page, setPage] = useState(0)
  const [profile, setProfile] = useState<any>(null)
  const [loading, setLoading] = useState(true)
  const [err, setErr] = useState('')
  const pageSize = 24

  const loadMembers = useCallback(async () => {
    setLoading(true)
    try {
      const r = await fmGet('/api/v2/members/all?limit=2000', 30000)
      setMembers(r.members || r.items || []); setErr('')
    } catch (e: any) { setErr(e.message) } finally { setLoading(false) }
    fmGet('/api/v2/groups').then((r) => {
      const m: Record<string, string> = {}
      for (const g of r.groups || r.items || []) {
        const id = String(g.group_id || g.chat_id || g.id || '')
        if (id && g.name) m[id] = String(g.name)
        if (id && g.group_name) m[id] = String(g.group_name)
      }
      setGroupMap(m)
    }).catch(() => {})
  }, [])
  useEffect(() => { loadMembers() }, [loadMembers])

  // ⌘K 搜人跳转：消费 sessionStorage fm-member-target，直接打开对应档案
  useEffect(() => {
    try {
      const t = JSON.parse(sessionStorage.getItem('fm-member-target') || 'null')
      sessionStorage.removeItem('fm-member-target')
      if (t?.id) { setQ(String(t.id)); openProfile(String(t.id)) }
    } catch {}
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  const openProfile = async (uid: string) => {
    try { setProfile({ ...(await fmGet('/api/v2/members/profile?user_id=' + encodeURIComponent(uid))), _uid: uid }) }
    catch (e: any) { toast.error('读取失败：' + e.message) }
  }

  const memberName = (m: any) => (Array.isArray(m.aliases) && m.aliases[0]) || m.name || m.nickname || String(m.user_id || m.sender_id || '')
  const resolveGroupName = (chatId: any, fallback?: string) => {
    const id = String(chatId || '')
    return groupMap[id] || (fallback && !fallback.startsWith('群 ') ? fallback : '') || fallback || id
  }

  const filtered = members
    .filter((m) => !q.trim() || `${(m.aliases || []).join(' ')} ${m.name || ''} ${m.nickname || ''} ${m.user_id || m.sender_id || ''}`.toLowerCase().includes(q.toLowerCase()))
    .sort((a, b) => sortBy === 'recent'
      ? String(b.last_at || '').localeCompare(String(a.last_at || ''))
      : Number(b.messages || 0) - Number(a.messages || 0))

  const totalPages = Math.max(1, Math.ceil(filtered.length / pageSize))
  const safePage = Math.min(page, totalPages - 1)
  const paged = filtered.slice(safePage * pageSize, (safePage + 1) * pageSize)

  return (
    <div className='space-y-6'>
      <PageHeader title='群友档案' desc={`已收录 ${fmtNum(members.length)} 位活跃成员，点击卡片查看长期画像与各群互动统计`}
        actions={
          <div className='flex flex-wrap items-center gap-2'>
            <div className='inline-flex rounded-lg border bg-muted/40 p-0.5 text-xs'>
              <button type='button' onClick={() => { setSortBy('messages'); setPage(0) }}
                className={`rounded-md px-2.5 py-1 transition-colors ${sortBy === 'messages' ? 'bg-background font-medium shadow-xs' : 'text-muted-foreground hover:text-foreground'}`}>发言最多</button>
              <button type='button' onClick={() => { setSortBy('recent'); setPage(0) }}
                className={`rounded-md px-2.5 py-1 transition-colors ${sortBy === 'recent' ? 'bg-background font-medium shadow-xs' : 'text-muted-foreground hover:text-foreground'}`}>最近活跃</button>
            </div>
            <Input value={q} onChange={(e) => { setQ(e.target.value); setPage(0) }} onKeyDown={(e) => { if (e.key === 'Escape') { setQ(''); setPage(0) } }} placeholder='搜昵称 / QQ 号…' className='h-9 w-full min-w-0 sm:w-56' />
            {q && <Button size='sm' variant='ghost' onClick={() => { setQ(''); setPage(0) }}>清除</Button>}
            <span className='text-xs text-muted-foreground'>{filtered.length} 人</span>
          </div>
        } />

      {loading && !members.length ? <PageSkeleton /> : err && !members.length ? <ErrorState message={'群友加载失败：' + err} onRetry={loadMembers} /> : paged.length ? (
        <div className='grid gap-4 sm:grid-cols-2 lg:grid-cols-3'>
          {paged.map((m, i) => {
            const uid = String(m.user_id || m.sender_id || '')
            const name = memberName(m)
            const rank = safePage * pageSize + i + 1
            return (
              <Card key={uid || i} role='button' tabIndex={0} onClick={() => openProfile(uid)} onKeyDown={(e) => { if (e.key === 'Enter') openProfile(uid) }}
                className='cursor-pointer transition-all hover:border-foreground/30 hover:shadow-sm focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring'>
                <CardContent className='flex flex-col gap-3 pt-5'>
                  <div className='flex items-start justify-between gap-3'>
                    <div className='flex min-w-0 items-center gap-3'>
                      <button type='button' aria-label={`与 ${name} 私聊`} title='点头像进私聊' className='shrink-0 rounded-full'
                        onClick={(e) => { e.stopPropagation(); jumpPrivateChat(uid) }}>
                        <QQAvatar id={uid} name={name} />
                      </button>
                      <div className='min-w-0'>
                        <div className='truncate text-sm font-semibold'>{name}</div>
                        <div className='font-mono text-xs text-muted-foreground'>QQ {uid}</div>
                      </div>
                    </div>
                    {sortBy === 'messages' && rank <= 3
                      ? <Badge variant='default' className='shrink-0'>TOP {rank}</Badge>
                      : <Badge variant='outline' className='shrink-0'>档案</Badge>}
                  </div>
                  <div className='flex items-center justify-between border-t pt-2.5 text-xs text-muted-foreground'>
                    <span>发言 <strong className='font-mono text-foreground'>{fmtNum(m.messages)}</strong> 条</span>
                    <span className='font-mono' title={m.last_at || ''}>{m.last_at ? `最近 ${relTime(m.last_at)}` : '—'}</span>
                  </div>
                </CardContent>
              </Card>
            )
          })}
        </div>
      ) : (
        <Card><CardContent className='py-10'><Empty>暂无匹配的群友数据</Empty></CardContent></Card>
      )}

      {filtered.length > pageSize && (
        <div className='flex items-center justify-between text-xs text-muted-foreground'>
          <span>共 {fmtNum(filtered.length)} 位 · 第 {safePage + 1} / {totalPages} 页</span>
          <div className='flex items-center gap-2'>
            <Button size='sm' variant='outline' disabled={safePage <= 0} onClick={() => setPage((p) => Math.max(0, p - 1))}>上一页</Button>
            <Button size='sm' variant='outline' disabled={safePage + 1 >= totalPages} onClick={() => setPage((p) => p + 1)}>下一页</Button>
          </div>
        </div>
      )}

      <Sheet open={!!profile} onOpenChange={(o) => { if (!o) setProfile(null) }}>
        <SheetContent className='w-full sm:max-w-lg'>
          <SheetHeader>
            <SheetTitle className='flex items-center justify-between gap-2 pr-6'>
              <span className='flex min-w-0 items-center gap-2'>
                <QQAvatar id={profile?._uid} name={(profile?.aliases && profile.aliases[0]) || profile?.name} />
                <span className='truncate'>{(profile?.aliases && profile.aliases[0]) || profile?.name || profile?.nickname || profile?._uid}</span>
              </span>
              {profile?._uid && (
                <Button size='sm' variant='outline' className='h-7 shrink-0 text-xs' onClick={async () => {
                  if (await copyTextUtil(String(profile._uid))) toast.success('已复制 QQ 号')
                  else toast.error('复制失败')
                }}>复制 QQ</Button>
              )}
            </SheetTitle>
            <SheetDescription className='font-mono'>QQ {profile?._uid}</SheetDescription>
          </SheetHeader>
          <div className='mt-4 space-y-4 overflow-y-auto px-4 pb-6'>
            {Array.isArray(profile?.aliases) && profile.aliases.length > 0 && (
              <div className='space-y-1.5'>
                <div className='text-xs font-medium text-muted-foreground'>曾用昵称</div>
                <div className='flex flex-wrap gap-1.5'>
                  {profile.aliases.map((al: string) => <Badge key={al} variant='secondary'>{al}</Badge>)}
                </div>
              </div>
            )}
            <div className='grid grid-cols-2 gap-3 text-xs'>
              <div className='rounded-lg border p-3'><div className='text-muted-foreground'>发言次数</div><div className='mt-1 text-base font-bold'>{fmtNum(profile?.messages ?? profile?.message_count ?? profile?.count)}</div></div>
              <div className='rounded-lg border p-3'><div className='text-muted-foreground'>活跃群数</div><div className='mt-1 text-base font-bold'>{fmtNum(profile?.per_group ? profile.per_group.length : (profile?.group_count ?? 0))}</div></div>
              <div className='rounded-lg border p-3'><div className='text-muted-foreground'>首次活跃</div><div className='mt-1 font-mono text-xs'>{(profile?.first_seen || '—').slice(0, 16)}</div></div>
              <div className='rounded-lg border p-3'><div className='text-muted-foreground'>最近活跃</div><div className='mt-1 font-mono text-xs'>{(profile?.last_seen || '—').slice(0, 16)}</div></div>
            </div>
            <Button size='sm' variant='outline' className='w-full' onClick={() => jumpPrivateChat(String(profile?._uid || ''))}>
              <MessageCircle className='mr-1.5 size-3.5' />进私聊（实时聊天）
            </Button>
            <div className='space-y-1.5'>
              <div className='text-xs font-medium text-muted-foreground'>发言趋势（近30天{profile?.peak_day ? ` · 峰值 ${profile.peak_day.date} ${fmtNum(profile.peak_day.messages)} 条` : ''}）</div>
              <TrendChart trend={profile?.trend} />
            </div>
            <div className='space-y-1.5'>
              <div className='text-xs font-medium text-muted-foreground'>各群发言量</div>
              <PerGroupBars rows={profile?.per_group} resolve={resolveGroupName} />
            </div>
            {(profile?.recent || []).length > 0 && (
              <div className='space-y-1.5'>
                <div className='text-xs font-medium text-muted-foreground'>近期发言记录</div>
                <div className='divide-y rounded-lg border px-3'>
                  {profile.recent.slice(0, 8).map((r: any, i: number) => (
                    <div key={i} className='py-2 text-xs'>
                      <div className='flex justify-between text-muted-foreground'><span>{resolveGroupName(r.chat_id, r.name)}</span><span className='font-mono'>{(r.at || '').slice(5, 16)}</span></div>
                      <div className='mt-0.5 break-words text-foreground'>{r.text || '[多媒体]'}</div>
                    </div>
                  ))}
                </div>
              </div>
            )}
          </div>
        </SheetContent>
      </Sheet>

    </div>
  )
}
