import { Suspense, lazy, useCallback, useEffect, useRef, useState } from 'react'
import { toast } from 'sonner'
const MsgTrendChart = lazy(() => import('./charts').then((m) => ({ default: m.MsgTrendChart })))
const RespHistChart = lazy(() => import('./charts').then((m) => ({ default: m.RespHistChart })))
const HoursChart = lazy(() => import('./charts').then((m) => ({ default: m.HoursChart })))
const ChartFallback = () => <div className='flex h-full items-center justify-center text-sm text-muted-foreground'>图表加载中…</div>
import {
  ArrowDown, ArrowUp, ArrowUpRight, BellOff, ChevronLeft, Compass, Cpu, ImagePlus, MessagesSquare, MoreVertical, Pin, PinOff, RefreshCw, Search, Send, ShieldCheck, SlidersHorizontal, Smile, Sparkles, Star, Trash2, Trophy, Users,
} from 'lucide-react'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { Input } from '@/components/ui/input'
import { Sheet, SheetContent, SheetDescription, SheetHeader, SheetTitle } from '@/components/ui/sheet'
import { Textarea } from '@/components/ui/textarea'
import {
  DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuSeparator, DropdownMenuTrigger,
} from '@/components/ui/dropdown-menu'
import { cn } from '@/lib/utils'
import { copyText, decodeEntities, fmGet, fmPost, fmtMs, fmtNum, fmtTime, highlightParts, imgSrc, isImeEnter, relTime } from '@/lib/fm-api'
import { confirmAsk, Empty, ErrorState, go, PageHeader, PageSkeleton, QQAvatar, RefreshStamp, useAutoRefresh } from './app'

function msgSender(m: any) {
  if (m && (m.is_bot || String(m.sender_id || '') === '3471095459')) return 'FM'
  return decodeEntities(m?.sender_card || m?.card || m?.sender_username || m?.sender_nickname || m?.nickname || m?.sender_name || '') || String(m?.sender_id || '未知')
}
function msgText(m: any, mentionNames: Record<string, string> = {}) {
  const t = decodeEntities(String(m?.body_text || m?.content || m?.text || '')).trim()
  if ((m?.images || []).length && (!t || /^\[图片\](?:\s*\[图片\])*$/.test(t))) return ''
  if (t) return t.replace(/\[CQ:at,qq=(\d+|all)(?:,[^\]]*)?\]/g, (_match, qq: string) =>
    qq === 'all' ? '@全体成员' : `@${mentionNames[qq] || qq}`)
    .replace(/\[CQ:record[^\]]*\]/g, '[语音]')
    .replace(/\[CQ:face[^\]]*\]/g, '[表情]')
    .replace(/\[CQ:reply[^\]]*\]/g, '')
    .replace(/\[CQ:image[^\]]*\]/g, (m?.images || []).length ? '' : '[图片]')
    .replace(/\[CQ:[a-zA-Z]+[^\]]*\]/g, '').trim()
  const imgs = m?.images || []
  return imgs.length ? `[图片 ×${imgs.length}]` : '[多媒体消息]'
}

function namesFromMessages(rows: any[]): Record<string, string> {
  return Object.fromEntries(rows.filter((row) => row.sender_id && msgSender(row) !== 'FM')
    .map((row) => [String(row.sender_id), msgSender(row)]))
}

function cleanPreview(raw: any, names: Record<string, string> = {}): string {
  return decodeEntities(String(raw || ''))
    .replace(/\[CQ:at,qq=(\d+|all)(?:,[^\]]*)?\]/g, (_m, qq: string) =>
      qq === 'all' ? '@全体成员' : `@${names[qq] || '某人'}`)
    .replace(/\[CQ:image[^\]]*\]/g, '[图片]')
    .replace(/\[CQ:record[^\]]*\]/g, '[语音]')
    .replace(/\[CQ:face[^\]]*\]/g, '[表情]')
    .replace(/\[CQ:reply[^\]]*\]/g, '')
    .replace(/\[CQ:[a-zA-Z]+[^\]]*\]/g, '')
    .replace(/\s+/g, ' ').trim()
}
async function loadMemberNames(): Promise<Record<string, string>> {
  const res = await fmGet('/api/v2/members/all?limit=1000')
  return Object.fromEntries((res.members || []).flatMap((member: any) => {
    const id = String(member.user_id || '')
    const name = String(member.aliases?.[0] || '').trim()
    return id && name && name !== id ? [[id, name]] : []
  }))
}

function HistoryImage({ src, className, onPreview }: { src: string; className: string; onPreview?: () => void }) {
  const [retry, setRetry] = useState(false)
  const [replacement, setReplacement] = useState('')
  const [unavailable, setUnavailable] = useState(false)

  useEffect(() => {
    if (!retry) return
    const controller = new AbortController()
    let url = ''
    fetch(src, { cache: 'reload', signal: controller.signal })
      .then((response) => {
        if (!response.ok || !response.headers.get('Content-Type')?.startsWith('image/')) {
          throw new Error('Image unavailable')
        }
        return response.blob()
      })
      .then((blob) => {
        if (controller.signal.aborted) return
        url = URL.createObjectURL(blob)
        setReplacement(url)
      })
      .catch(() => { if (!controller.signal.aborted) setUnavailable(true) })
    return () => {
      controller.abort()
      if (url) URL.revokeObjectURL(url)
    }
  }, [src, retry])

  if (unavailable) return (
    <span className='inline-flex min-h-20 min-w-28 flex-col items-center justify-center gap-1 rounded-lg border border-dashed bg-muted/30 px-3 py-2 text-xs text-muted-foreground'>
      图片暂时无法加载
      <span className='flex gap-2'>
        <button type='button' className='underline' onClick={(e) => { e.stopPropagation(); setUnavailable(false); setRetry(false); setReplacement(''); setTimeout(() => setRetry(true), 50) }}>重试</button>
        <a className='underline' href={src} target='_blank' rel='noreferrer' onClick={(e) => e.stopPropagation()}>看原图</a>
      </span>
    </span>)
  if (retry && !replacement) return <span className='inline-flex min-h-20 min-w-28 items-center justify-center rounded-lg bg-muted/40 text-xs text-muted-foreground'>正在重新加载图片…</span>
  const img = (
    <img src={replacement || src} alt='消息图片' loading='lazy' referrerPolicy='no-referrer' className={className}
      onError={() => { if (replacement) setUnavailable(true); else setRetry(true) }} />)
  if (onPreview) return (
    <button type='button' title='点击放大' aria-label='放大图片' className='inline-block max-w-full cursor-zoom-in'
      onClick={(e) => { e.stopPropagation(); onPreview() }}>{img}</button>)
  return (
    <a href={src} target='_blank' rel='noreferrer' onClick={(e) => e.stopPropagation()} title='点击看原图' className='inline-block max-w-full'>{img}</a>)
}

function MessageSheet({ msg, groupMap, mentionNames = {}, onClose }: { msg: any; groupMap: Record<string, string>; mentionNames?: Record<string, string>; onClose: () => void }) {
  const [lightbox, setLightbox] = useState<{ imgs: string[]; i: number } | null>(null)
  const imgs = (msg?.images || []).map(imgSrc).filter(Boolean)
  const cid = String(msg?.chat_id || msg?.group_id || '')
  return (
    <Sheet open={!!msg} onOpenChange={(o) => { if (!o) onClose() }}>
      <SheetContent className='w-full sm:max-w-lg'>
        <SheetHeader>
          <SheetTitle className='flex items-center gap-2'>
            <QQAvatar id={msg?.is_bot ? '3471095459' : msg?.sender_id} name={msgSender(msg)} />
            <span>{msgSender(msg)}</span>
          </SheetTitle>
          <SheetDescription>{(cid && groupMap[cid]) || (cid ? `会话 ${cid}` : '私聊')} · {fmtTime(msg?.recorded_at || msg?.created_at)}</SheetDescription>
        </SheetHeader>
        <div className='mt-4 space-y-4 overflow-y-auto px-4 pb-6'>
          <div className='grid grid-cols-2 gap-3 text-xs'>
            <div className='rounded-lg border bg-muted/40 p-3'>
              <div className='text-muted-foreground'>发送者 ID</div>
              <div className='mt-1 font-mono font-medium'>{msg?.sender_id || '—'}</div>
            </div>
            <div className='rounded-lg border bg-muted/40 p-3'>
              <div className='text-muted-foreground'>会话 ID</div>
              <div className='mt-1 font-mono font-medium'>{cid || '私聊'}</div>
            </div>
          </div>
          {isRecalled(msg)
            ? <RecallFold msg={msg} mentionNames={mentionNames} onPreview={(list, i) => setLightbox({ imgs: list, i })} />
            : (<>
              {msgText(msg, mentionNames) && <div className='whitespace-pre-wrap break-words rounded-lg border bg-muted/30 p-3.5 text-sm leading-relaxed'><RichText text={msgText(msg, mentionNames)} />{firstUrl(msgText(msg, mentionNames)) && <LinkPreviewCard url={firstUrl(msgText(msg, mentionNames))} />}</div>}
              <VoiceBubble msg={msg} />
              {imgs.length > 0 && (
                <div className='space-y-2'>
                  {imgs.map((u: string, i: number) => (
                    <HistoryImage key={u + i} src={u} className='max-h-96 w-full rounded-lg border object-contain bg-muted/20' onPreview={() => setLightbox({ imgs, i })} />
                  ))}
                </div>
              )}
            </>)}
          {lightbox && <Lightbox images={lightbox.imgs} index={lightbox.i} onClose={() => setLightbox(null)} />}
        </div>
      </SheetContent>
    </Sheet>
  )
}


/* ── 通用增强：大图预览 / 撤回折叠 / 语音 / 链接预览 / 长消息折叠 ── */
export function audioUrlOf(m: any): string {
  const direct = m?.audio_url || m?.record_url || m?.voice_url || ''
  if (typeof direct === 'string' && direct) return direct
  const body = String(m?.body_text || '')
  const mm = body.match(/\[CQ:record,[^\]]*?url=([^,\]]+)/) || body.match(/\[CQ:record,[^\]]*?file=(https?:\/\/[^,\]]+)/)
  return mm ? mm[1].replace(/&amp;/g, '&') : ''
}
export function isVoiceMsg(m: any): boolean {
  return !!(m?.is_voice || audioUrlOf(m) || String(m?.body_text || '').includes('[CQ:record'))
}
export function isRecalled(m: any): boolean {
  return !!(m?.recalled || m?.is_recalled || m?.is_recall || m?.deleted || m?.is_deleted)
}

export function Lightbox({ images, index, onClose }: { images: string[]; index: number; onClose: () => void }) {
  const [idx, setIdx] = useState(index)
  const [scale, setScale] = useState(1)
  const [tx, setTx] = useState(0)
  const [ty, setTy] = useState(0)
  const [dragY, setDragY] = useState(0)
  const touchRef = useRef<any>(null)
  const closedRef = useRef(false)
  const close = useCallback((fromPop = false) => {
    if (closedRef.current) return
    closedRef.current = true
    onClose()
    if (!fromPop) { try { history.back() } catch {} }
  }, [onClose])
  useEffect(() => {
    try { history.pushState({ fmLightbox: true }, '') } catch {}
    const onPop = () => close(true)
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') close()
      if (e.key === 'ArrowLeft') setIdx((i) => Math.max(0, i - 1))
      if (e.key === 'ArrowRight') setIdx((i) => Math.min(images.length - 1, i + 1))
    }
    window.addEventListener('popstate', onPop)
    window.addEventListener('keydown', onKey)
    const prevOverflow = document.body.style.overflow
    document.body.style.overflow = 'hidden'
    return () => {
      window.removeEventListener('popstate', onPop)
      window.removeEventListener('keydown', onKey)
      document.body.style.overflow = prevOverflow
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])
  useEffect(() => { setScale(1); setTx(0); setTy(0); setDragY(0) }, [idx])
  const dist = (t: any) => Math.hypot(t[0].clientX - t[1].clientX, t[0].clientY - t[1].clientY)
  const onTouchStart = (e: any) => {
    if (e.touches.length === 2) touchRef.current = { mode: 'pinch', d: dist(e.touches), scale }
    else if (e.touches.length === 1) touchRef.current = { mode: 'drag', x: e.touches[0].clientX, y: e.touches[0].clientY, tx, ty }
  }
  const onTouchMove = (e: any) => {
    const st = touchRef.current
    if (!st) return
    if (st.mode === 'pinch' && e.touches.length === 2) {
      e.preventDefault()
      setScale(Math.max(1, Math.min(4, st.scale * dist(e.touches) / Math.max(1, st.d))))
    } else if (st.mode === 'drag' && e.touches.length === 1) {
      const dx = e.touches[0].clientX - st.x
      const dy = e.touches[0].clientY - st.y
      if (scale > 1) { setTx(st.tx + dx); setTy(st.ty + dy) }
      else if (dy > 0) setDragY(dy)
    }
  }
  const onTouchEnd = () => {
    if (scale <= 1 && dragY > 90) { close(); return }
    setDragY(0)
    if (scale <= 1.02) { setScale(1); setTx(0); setTy(0) }
    touchRef.current = null
  }
  const src = images[idx]
  if (!src) return null
  return (
    <div data-testid='fm-lightbox' role='dialog' aria-label='图片预览'
      className='fixed inset-0 z-[100] flex items-center justify-center bg-black/92'
      style={{ opacity: dragY ? Math.max(0.55, 1 - dragY / 500) : 1 }}
      onClick={() => close()}
      onTouchStart={onTouchStart} onTouchMove={onTouchMove} onTouchEnd={onTouchEnd}>
      <button type='button' aria-label='关闭预览' data-testid='fm-lightbox-close'
        className='absolute right-4 z-10 flex size-11 items-center justify-center rounded-full bg-white/15 text-2xl leading-none text-white backdrop-blur active:bg-white/30'
        style={{ top: 'max(1rem, env(safe-area-inset-top))' }}
        onClick={(e) => { e.stopPropagation(); close() }}>×</button>
      {images.length > 1 && (
        <>
          <button type='button' aria-label='上一张' className='absolute left-3 top-1/2 z-10 flex size-11 -translate-y-1/2 items-center justify-center rounded-full bg-white/15 text-2xl text-white' disabled={idx <= 0}
            onClick={(e) => { e.stopPropagation(); setIdx((i) => Math.max(0, i - 1)) }}>‹</button>
          <button type='button' aria-label='下一张' className='absolute right-3 top-1/2 z-10 flex size-11 -translate-y-1/2 items-center justify-center rounded-full bg-white/15 text-2xl text-white' disabled={idx >= images.length - 1}
            onClick={(e) => { e.stopPropagation(); setIdx((i) => Math.min(images.length - 1, i + 1)) }}>›</button>
          <div className='absolute bottom-6 left-1/2 z-10 -translate-x-1/2 rounded-full bg-white/15 px-3 py-1 text-xs text-white' style={{ bottom: 'max(1.5rem, env(safe-area-inset-bottom))' }}>{idx + 1} / {images.length}</div>
        </>
      )}
      <img src={src} alt='大图预览' draggable={false}
        className='max-h-full max-w-full select-none object-contain'
        style={{ transform: `translate(${tx}px, ${ty + dragY}px) scale(${scale})`, transition: touchRef.current ? 'none' : 'transform .18s' }}
        onClick={(e) => e.stopPropagation()}
        onDoubleClick={(e) => { e.stopPropagation(); if (scale > 1) { setScale(1); setTx(0); setTy(0) } else setScale(2) }} />
      <a href={src} target='_blank' rel='noreferrer' onClick={(e) => e.stopPropagation()}
        className='absolute left-4 z-10 rounded-full bg-white/15 px-3 py-2 text-xs text-white' style={{ top: 'max(1rem, env(safe-area-inset-top))' }}>看原图</a>
    </div>
  )
}

export function VoiceBubble({ msg }: { msg: any }) {
  const url = audioUrlOf(msg)
  if (!isVoiceMsg(msg)) return null
  if (!url) return <div className='mt-1 text-xs opacity-80'>🎙 语音消息（归档无音频地址，无法播放）</div>
  return (
    <div className='mt-1' onClick={(e) => e.stopPropagation()}>
      <div className='mb-1 text-xs opacity-80'>🎙 语音消息</div>
      <audio controls preload='none' src={url} className='h-9 w-56 max-w-full' />
    </div>
  )
}

const URL_RE = /(https?:\/\/[^\s<>"'，。；）】]+)/g
export function firstUrl(text: string): string {
  const m = String(text || '').match(URL_RE)
  return m ? m[0] : ''
}
export function LinkPreviewCard({ url }: { url: string }) {
  const [info, setInfo] = useState<any>(null)
  useEffect(() => {
    let alive = true
    fmGet('/api/v2/link-preview?url=' + encodeURIComponent(url), 10000)
      .then((r) => { if (alive) setInfo(r) }).catch(() => { if (alive) setInfo({ ok: false }) })
    return () => { alive = false }
  }, [url])
  if (!info) return <div className='mt-2 rounded-lg border bg-muted/30 px-3 py-2 text-xs text-muted-foreground'>链接预览加载中…</div>
  if (!info.ok || !info.title) return null
  return (
    <a href={url} target='_blank' rel='noreferrer' onClick={(e) => e.stopPropagation()}
      className='mt-2 flex gap-3 rounded-lg border bg-card/80 p-2.5 text-left no-underline hover:bg-muted/50'>
      {info.image ? <img src={info.image} alt='' referrerPolicy='no-referrer' className='size-14 shrink-0 rounded object-cover' onError={(e: any) => { e.currentTarget.style.display = 'none' }} /> : null}
      <span className='min-w-0'>
        <span className='block truncate text-[13px] font-medium text-foreground'>{info.title}</span>
        {info.description && <span className='mt-0.5 line-clamp-2 block text-xs text-muted-foreground'>{info.description}</span>}
        <span className='mt-0.5 block truncate text-[11px] text-muted-foreground'>{info.site || url}</span>
      </span>
    </a>
  )
}

export function RichText({ text, q = '' }: { text: string; q?: string }) {
  const [expanded, setExpanded] = useState(false)
  const long = text.length > 600 || text.split('\n').length > 12
  const shown = long && !expanded ? text.slice(0, 600) + '…' : text
  const renderPlain = (chunk: string, key: string) => {
    if (q.trim()) return <span key={key}>{highlightParts(chunk, q.trim()).map((part, i) => part.hit ? <mark key={i} className='fm-hit'>{part.t}</mark> : <span key={i}>{part.t}</span>)}</span>
    return <span key={key}>{chunk}</span>
  }
  const parts = shown.split(URL_RE)
  return (
    <span>
      {parts.map((part, i) => /^https?:\/\//.test(part)
        ? <a key={i} href={part} target='_blank' rel='noreferrer' onClick={(e) => e.stopPropagation()} className='break-all underline decoration-dotted underline-offset-2'>{part}</a>
        : renderPlain(part, String(i)))}
      {long && (
        <button type='button' className='mt-1 block text-xs font-medium text-primary underline' onClick={(e) => { e.stopPropagation(); setExpanded((v) => !v) }}>
          {expanded ? '收起长消息' : `展开全文（共 ${text.length} 字）`}
        </button>
      )}
    </span>
  )
}

export function RecallFold({ msg, mentionNames = {}, onPreview }: { msg: any; mentionNames?: Record<string, string>; onPreview?: (imgs: string[], i: number) => void }) {
  const [open, setOpen] = useState(false)
  const original = String(msg?.recall_text || '').trim()
  const bodyText = msgText({ ...msg, body_text: original || msg?.body_text }, mentionNames)
  const imgs = (msg?.images || []).map(imgSrc).filter(Boolean)
  const hasOriginal = !!(bodyText || imgs.length)
  return (
    <div className='w-fit max-w-full'>
      <button type='button' data-testid='fm-recall-fold' aria-expanded={open}
        className='rounded-full border border-dashed bg-muted/50 px-3 py-1.5 text-xs text-muted-foreground active:bg-muted'
        onClick={(e) => { e.stopPropagation(); setOpen((v) => !v) }}>
        {msgSender(msg)} 撤回了一条消息 {open ? '▾ 点击收起' : '▸ 点击查看'}
      </button>
      {open && (
        <div className='mt-1.5 rounded-2xl rounded-tl-sm border border-dashed bg-card px-3.5 py-2 text-sm leading-relaxed text-card-foreground'>
          <div className='mb-1 text-[11px] text-muted-foreground'>归档原文（仅后台登录可见）</div>
          {hasOriginal ? (
            <>
              {bodyText && <RichText text={bodyText} />}
              {imgs.length > 0 && (
                <div className='mt-2 flex flex-wrap gap-1.5'>
                  {imgs.map((u: string, i: number) => (
                    <HistoryImage key={u + i} src={u} className='h-auto max-h-56 max-w-full rounded-lg border object-cover sm:max-w-60'
                      onPreview={onPreview ? () => onPreview(imgs, i) : undefined} />
                  ))}
                </div>
              )}
              <VoiceBubble msg={msg} />
            </>
          ) : <span className='text-muted-foreground'>归档无原文记录</span>}
        </div>
      )}
    </div>
  )
}

/* ── 1. 概览 ── */
export function OverviewPage() {
  const [data, setData] = useState<any>(null)
  const [doctor, setDoctor] = useState<any>(null)
  const [errOpen, setErrOpen] = useState(false)
  const [fails, setFails] = useState<string[]>([])
  const [refreshAt, setRefreshAt] = useState<number | null>(null)
  const [busyBtn, setBusyBtn] = useState('')
  const load = useCallback(async () => {
    const failed: string[] = []
    const wrap = (name: string, p: Promise<any>, fb: any) => p.catch((e: any) => { failed.push(`${name}：${e?.message || '失败'}`); return fb })
    const [mod, hl, grp, msgs, aMsg, aLat, lb, fmbot, ov] = await Promise.all([
      wrap('模型', fmGet('/api/v2/models'), {}),
      wrap('拟人', fmGet('/api/v2/humanlike'), { scopes: [] }),
      wrap('群列表', fmGet('/api/v2/groups'), { items: [] }),
      wrap('最新消息', fmGet('/api/v2/messages?limit=40'), { rows: [] }),
      wrap('消息趋势', fmGet('/api/v2/analytics/messages?days=7'), { daily: [] }),
      wrap('延迟', fmGet('/api/v2/analytics/latency?days=7'), { ms: {}, histogram: [] }),
      wrap('跟打成绩', fmGet('/api/v2/members/leaderboard?days=7&limit=12'), {}),
      wrap('FM核心', fmGet('/api/v2/fmbot/overview', 8000), null),
      wrap('盯梢汇总', fmGet('/api/v2/overview', 12000), null),
    ])
    setFails(failed); setRefreshAt(Date.now())
    const groups = grp.items || grp.groups || []
    const groupMap: Record<string, string> = {}
    groups.forEach((g: any) => { if (g.group_id != null) groupMap[String(g.group_id)] = g.name || String(g.group_id) })
    setData({ mod, hl, groups, groupMap, msgs, aMsg, aLat, lb, quota: null, errs: null, fmbot, watch: ov?.watch || null })
    fmGet('/api/v2/models/apifuli', 15000).then((a:any)=>setData((prev:any)=>(prev?{...prev,apifuli:a}:prev))).catch(()=>{})
    fmGet('/api/v2/models/apifuli/nightly', 15000).then((n:any)=>setData((prev:any)=>(prev?{...prev,nightly:n}:prev))).catch(()=>{})
    fmGet('/api/v2/models/quota', 20000).then((q) => setData((prev: any) => (prev ? { ...prev, quota: q, quotaErr: '' } : prev)))
      .catch((e: any) => setData((prev: any) => (prev ? { ...prev, quotaErr: e?.message || '额度加载失败' } : prev)))
    fmGet('/api/errors/stats', 8000).then((e) => setData((prev: any) => (prev ? { ...prev, errs: e } : prev)))
      .catch((e: any) => setFails((prev) => [...prev, `异常统计：${e?.message || '失败'}`]))
  }, [])

  useEffect(() => { load() }, [load])
  useAutoRefresh(load, 60000)

  const runSleep = async () => {
    if (!(await confirmAsk('执行夜间记忆整理 (Sleep)？', '去重记忆文件、压缩空行并清理过期备份。'))) return
    setBusyBtn('sleep')
    try {
      const r = await fmPost('/api/v2/memory/sleep', {})
      toast.success(`整理完成：清理 ${r.cleaned_files || 0} 个文件，节省 ${r.lines_saved || 0} 行`)
    } catch (e: any) { toast.error('整理失败：' + e.message) } finally { setBusyBtn('') }
  }

  const runDoctor = async () => {
    setBusyBtn('doctor')
    try { setDoctor(await fmGet('/api/v2/doctor', 30000)) }
    catch (e: any) { toast.error('体检失败：' + e.message) } finally { setBusyBtn('') }
  }

  if (!data) return <PageSkeleton variant='overview' />

  const daily = (data.aMsg?.daily || []).map((d: any) => ({ ...d, day: String(d.date || '').slice(5) }))
  const hist = data.aLat?.histogram || []
  const todayTotal = daily.length ? daily[daily.length - 1].total || 0 : 0
  const p50 = data.aLat?.ms?.p50 || 0
  const p90 = data.aLat?.ms?.p90 || 0
  const curProvider = data.mod?.active_model_label || data.mod?.current_provider || '—'
  const msgList = data.msgs?.rows || []
  const curAccCard = (data.quota?.account_cards || []).find((c: any) => c.is_current) || (data.quota?.account_cards || [])[0]
  const health = data.fmbot?.health || null
  const coreOk = health ? !!health.ok : null
  const pendingApprovals = (data.fmbot?.approvals || []).filter((a: any) => a.status === 'pending').length
  const watch = data.watch || null
  const activeGoals = watch ? (watch.active ?? 0)
    : (data.fmbot?.goals || []).filter((g: any) => g.status === 'active' || g.status === 'running').length
  const errTrend: any[] = data.errs?.trend || []
  const err7 = errTrend.reduce((sum: number, d: any) => sum + (Number(d.count) || 0), 0)
  const errToday = errTrend.length ? Number(errTrend[errTrend.length - 1].count) || 0 : 0
  const slowToday = Number(data.errs?.slow_today || 0)
  const isApifuli = /apifuli/i.test(curProvider)
  const quotaAlert = (curAccCard?.bars || []).some((b: any) => b.status === 'danger' || b.status === 'warn')
  // overview.watch 与 fmbot goals 按 id 合并去重：watch 的到期推算/结果为准，goals 补标题等字段
  const watchById = new Map<string, any>((watch?.items || []).map((w: any) => [String(w.id), w]))
  const mergedGoals = [...(data.fmbot?.goals || [])]
  for (const w of watch?.items || []) {
    if (!mergedGoals.some((g: any) => String(g.id) === String(w.id))) mergedGoals.push(w)
  }
  const goalList = mergedGoals.map((g0: any) => {
    const w = watchById.get(String(g0.id))
    const g = w ? { ...g0, ...w, title: g0.title || w.title } : g0
    const lastRun = g.last_run_at ? (typeof g.last_run_at === 'number' ? (g.last_run_at < 1e12 ? g.last_run_at * 1000 : g.last_run_at) : Date.parse(String(g.last_run_at).replace(' ', 'T'))) : 0
    const intervalMs = Math.max(1, Number(g.interval_min) || 0) * 60000
    const nextDue = g.status === 'active' && lastRun ? lastRun + intervalMs : 0
    const wNext = g.next_run_at ? Number(g.next_run_at) * 1000 : 0
    const effNext = wNext || nextDue
    return { ...g, _lastRun: lastRun, _nextDue: effNext,
      _overdue: g.overdue != null ? !!g.overdue : (!!effNext && effNext < Date.now()),
      _dueSoon: g.due_soon != null ? !!g.due_soon : (!!effNext && effNext >= Date.now() && effNext - Date.now() < 3600000) }
  }).sort((a: any, b: any) => (Number(b._overdue) - Number(a._overdue)) || ((a._nextDue || Infinity) - (b._nextDue || Infinity)))
  const dueGoals = goalList.filter((g: any) => g._overdue || g._dueSoon)
  const jumpToChat = (m: any) => {
    const cid = String(m.chat_id || m.group_id || '')
    if (cid) {
      const kind = (m.kind_key === 'ChatPrivate' || m.kind_key === 'ChatDirect') ? 'private' : 'group'
      const tsMs = Date.parse(String(m.recorded_at || '').replace(' ', 'T').replace(/\+0000$/, 'Z'))
      try { sessionStorage.setItem('fm-chat-target', JSON.stringify({
        id: cid, kind,
        ts: Number.isFinite(tsMs) ? Math.floor(tsMs / 1000) : undefined,
        sender_id: m.sender_id || '', prompt: msgText(m).slice(0, 80), duration_ms: 0,
      })) } catch {}
    }
    go('chat')
  }
  // 最新消息：同人同会话连续消息合并成一行，只展示最近 6 组
  const groupedMsgs: any[] = []
  for (const m of msgList) {
    const last = groupedMsgs[groupedMsgs.length - 1]
    if (last && String(last.m.sender_id || '') === String(m.sender_id || '')
      && String(last.m.chat_id || '') === String(m.chat_id || '') && !!last.m.is_bot === !!m.is_bot) {
      last.count += 1; last.items.push(m)
    } else groupedMsgs.push({ m, count: 1, items: [m] })
    if (groupedMsgs.length >= 6 && groupedMsgs[groupedMsgs.length - 1].m !== m) break
  }
  const latestMsgs = groupedMsgs.slice(0, 6)
  const scoreFold = (m: any): string => {
    const t = msgText(m)
    const hit = t.match(/速度\s*([\d.]+)/)
    if (hit && /(击键|键准|字数|第.+段)/.test(t)) return `打了 ${hit[1]} 字/分`
    return ''
  }
  const mentionsFM = (m: any): boolean => {
    const raw = String(m?.body_text || m?.content || m?.text || '')
    return /\[CQ:at,qq=3471095459[,\]]/.test(raw) || /(^|\s)@FM\b/i.test(raw)
  }
  // 右侧待处理：待审批（社交+高危）/ 技能失败 / 慢轨迹 / 额度
  const socialPending = (data.fmbot?.social_events || []).filter((e: any) => e.status === 'pending')
  const approvalPending = (data.fmbot?.approvals || []).filter((a: any) => a.status === 'pending')
  const skillFails = (data.fmbot?.builtin_skills || [])
    .map((sk: any) => ({ sk, fail: (sk.recent_calls || []).find((c: any) => !c.ok) }))
    .filter((x: any) => x.fail && (x.sk.fail_calls || 0) > 0)
    .sort((a: any, b: any) => (b.sk.last_call_at || 0) - (a.sk.last_call_at || 0)).slice(0, 3)
  const slowTraces = [...(data.fmbot?.traces || [])]
    .filter((t: any) => (t.duration_ms || 0) >= 15000)
    .sort((a: any, b: any) => (b.duration_ms || 0) - (a.duration_ms || 0)).slice(0, 3)
  const quotaBars = (data.quota?.account_cards || []).flatMap((c: any) =>
    (c.bars || []).map((b: any) => ({ ...b, card: c.name || c.id || '' })))
  const apifuliBal = data.apifuli?.balance
  // 主力/接力/杂活实测状态：全部读真实配置与 traces，不写死模型名
  const activeFamilyModel = (data.mod?.families || []).flatMap((f: any) => f.models || []).find((m: any) => m.active)
  const mainModel = activeFamilyModel ? `${activeFamilyModel.name}${data.mod?.current_effort ? ' · ' + String(data.mod.current_effort).replace(/^./, (c: string) => c.toUpperCase()) : ''}` : (data.mod?.active_model_label || data.mod?.current_model || '—')
  const latestTrace = [...(data.fmbot?.traces || [])].sort((a: any, b: any) => (b.created_at || 0) - (a.created_at || 0))[0]
  const latestActual = latestTrace?.provider || ''
  const latestChain: string[] = latestTrace?.steps?.[0]?.provider_chain || []
  const fallback = data.quota?.fallback || null
  const relayChain = [
    health?.agy_model || data.mod?.current_model,
    health?.codex_model,
    data.apifuli?.model ? `apifuli/${data.apifuli.model}` : '',
    health?.deepseek_model,
  ].filter(Boolean) as string[]
  const nightlyOn = Object.entries(data.nightly?.switches || {}).filter(([, v]) => v).length
  const nightlyTotal = Object.keys(data.nightly?.switches || {}).length
  const decidePending = async (kind: 'social' | 'approval', item: any, approve: boolean) => {
    const label = kind === 'social' ? '社交待审' : (item.title || '高危操作')
    if (!(await confirmAsk(`${approve ? '批准' : '拒绝'}${label}？`,
      approve ? '批准后将真实执行。' : '拒绝后该申请作废。', !approve))) return
    setBusyBtn(`${kind}-${item.id}`)
    try {
      await fmPost(kind === 'social' ? '/api/v2/social/decide' : '/api/v2/fmbot/approvals',
        { id: item.id, approve }, 20000)
      toast.success(approve ? '已批准' : '已拒绝')
      await load()
    } catch (e: any) { toast.error(e?.message || '处理失败') } finally { setBusyBtn('') }
  }

  return (
    <div className='fm-overview flex flex-col gap-3 sm:gap-4 lg:min-h-[calc(100dvh-9.5rem)]'>
      <PageHeader
        title='概览'
        desc={
          <span className='inline-flex flex-wrap items-center gap-2'>
            <span className={cn('inline-flex items-center gap-1.5 rounded-full px-2 py-0.5 text-xs font-medium',
              coreOk ? 'bg-emerald-500/10 text-emerald-600 dark:text-emerald-400'
                : coreOk === false ? 'bg-rose-500/10 text-rose-600 dark:text-rose-400'
                : 'bg-muted text-muted-foreground')}>
              <span className={cn('size-1.5 rounded-full', coreOk ? 'bg-emerald-500 animate-pulse' : coreOk === false ? 'bg-rose-500' : 'bg-muted-foreground/50')} />
              {coreOk ? 'FMBot 在线' : coreOk === false ? 'FMBot 核心无响应' : 'FMBot 状态未知'}
              {(data.fmbot?.builtin_skills || []).length ? ` · ${data.fmbot.builtin_skills.length} 项原生能力` : ''}
            </span>
            <span>· 7 日中位延迟 {fmtMs(p50)}</span>
          </span>
        }
        actions={
          <>
            <RefreshStamp at={refreshAt} />
            <Button variant='outline' size='sm' disabled={!!busyBtn} onClick={runSleep}><Sparkles className='mr-1.5 size-3.5' />{busyBtn === 'sleep' ? '整理中…' : '记忆整理'}</Button>
            <Button variant='outline' size='sm' disabled={!!busyBtn} onClick={runDoctor}><ShieldCheck className='mr-1.5 size-3.5' />{busyBtn === 'doctor' ? '体检中…' : '系统体检'}</Button>
            <Button variant='outline' size='sm' onClick={() => load()}><RefreshCw className='mr-1.5 size-3.5' />刷新</Button>
            <Button size='sm' className='shadow-xs shadow-primary/20' onClick={() => go('models')}>切换模型</Button>
          </>
        }
      />

      {fails.length > 0 && (
        <div className='flex flex-wrap items-center gap-2 rounded-xl border border-rose-500/30 bg-rose-500/5 px-3 py-2 text-xs text-rose-600 dark:text-rose-400' role='alert'>
          <span>部分数据加载失败（下方对应数字可能不完整）：{fails.join('；')}</span>
          <button type='button' className='underline' onClick={() => load()}>重试</button>
        </div>
      )}
      {/* 服务状态与待处理（全部来自真实接口：fmbot/overview、models/quota、errors/stats） */}
      <Card>
        <CardContent className='flex flex-wrap items-start gap-x-8 gap-y-4 py-3.5'>
          <div className='min-w-0'>
            <div className='text-xs font-medium text-muted-foreground'>服务状态</div>
            <div className='mt-2 flex flex-wrap items-center gap-1.5'>
              {[
                { label: 'FM 核心', on: coreOk, off: '无响应', alarm: true },
                { label: 'QQ 通道', on: health ? !!health.onebot_enabled : null, off: '未启用', alarm: false },
                { label: 'Matrix', on: health ? !!health.matrix_enabled : null, off: '未启用', alarm: false },
              ].map((c) => (
                <span key={c.label} className={cn('inline-flex items-center gap-1.5 rounded-full px-2.5 py-1 text-[13px] font-medium ring-1',
                  c.on ? 'bg-emerald-500/10 text-emerald-700 ring-emerald-500/20 dark:text-emerald-400'
                    : c.on === false && c.alarm ? 'bg-rose-500/10 text-rose-600 ring-rose-500/20 dark:text-rose-400'
                    : 'bg-muted/60 text-muted-foreground ring-border')}>
                  <span className={cn('size-1.5 rounded-full', c.on ? 'bg-emerald-500' : c.on === false && c.alarm ? 'bg-rose-500' : 'bg-muted-foreground/40')} />
                  {c.label}{c.on === null ? ' 未知' : c.on ? '' : ` ${c.off}`}
                </span>
              ))}
            </div>
          </div>

          <div className='min-w-0 cursor-pointer' onClick={() => go('models')} title='模型与额度'>
            <div className='flex items-center gap-2 text-xs font-medium text-muted-foreground'>
              当前模型{quotaAlert && <span className='rounded-full bg-amber-500/15 px-1.5 py-px text-[11px] font-semibold text-amber-600 dark:text-amber-400'>额度告警</span>}
            </div>
            <div className='mt-1.5 truncate font-mono text-base font-semibold text-foreground'>{curProvider}</div>
            {isApifuli ? <div className='mt-1 text-xs text-muted-foreground'>{data.apifuli?.balance ? `余额 ${Number(data.apifuli.balance.remaining ?? 0).toFixed(2)} ${data.apifuli.balance.unit || 'USD'} · 今日 ${data.apifuli.balance.today_requests ?? '—'} 次` : '余额同步中…'}</div> : (!data.quota && !data.quotaErr && <div className='mt-1 text-xs text-muted-foreground'>额度同步中…</div>)}
            {data.quotaErr && <div className='mt-1 text-xs text-rose-500'>额度加载失败：{data.quotaErr}</div>}
            {!isApifuli && curAccCard?.bars?.length > 0 && (
              <div className='mt-2 flex flex-wrap gap-4'>
                {curAccCard.bars.slice(0, 2).map((b: any) => {
                  const pct = Math.max(0, Math.min(100, Number(b.pct ?? 0)))
                  const cls = b.status === 'danger' ? 'bg-rose-500' : b.status === 'warn' ? 'bg-amber-500' : 'bg-primary/70'
                  return (
                    <div key={b.label} className='w-36'>
                      <div className='flex items-center justify-between text-xs'>
                        <span className='truncate text-muted-foreground'>{b.label}</span>
                        <span className='font-mono font-semibold tabular-nums'>{b.pct_text}</span>
                      </div>
                      <div className='mt-1 h-1.5 overflow-hidden rounded-full bg-muted'>
                        <div className={cn('h-full rounded-full transition-all', cls)} style={{ width: `${pct}%` }} />
                      </div>
                    </div>
                  )
                })}
              </div>
            )}
          </div>

          <div className='min-w-0'>
            <div className='text-xs font-medium text-muted-foreground'>待处理</div>
            <div className='mt-2 flex flex-wrap items-center gap-1.5 text-[13px]'>
              {(data.fmbot?.social_pending || 0) > 0 && (
                <button type='button' onClick={() => go('skills')} title='处理好友/入群待审'
                  className='rounded-full bg-amber-500/15 px-2.5 py-1 font-medium text-amber-700 ring-1 ring-amber-500/30 hover:bg-amber-500/25 dark:text-amber-400'>
                  社交待审 {data.fmbot.social_pending}
                </button>
              )}
              {pendingApprovals > 0 && (
                <button type='button' onClick={() => go('skills')} title='去处理待审批'
                  className='rounded-full bg-amber-500/15 px-2.5 py-1 font-medium text-amber-700 ring-1 ring-amber-500/30 transition-colors hover:bg-amber-500/25 dark:text-amber-400'>
                  待审批 {pendingApprovals}
                </button>
              )}
              {data.errs && errToday > 0 && (
                <button type='button' onClick={() => setErrOpen(true)} title='查看今日异常明细'
                  className='rounded-full bg-rose-500/10 px-2.5 py-1 font-medium text-rose-600 ring-1 ring-rose-500/25 transition-colors hover:bg-rose-500/20 dark:text-rose-400'>
                  今日异常 {errToday} · 7 日 {err7}
                </button>
              )}
              {slowToday > 0 && (<button type='button' onClick={() => setErrOpen(true)} title='慢接口明细（不计入异常）' className='rounded-full bg-muted/60 px-2.5 py-1 font-medium text-muted-foreground ring-1 ring-border hover:bg-muted'>慢接口 {slowToday}</button>)}
              {activeGoals > 0 && (
                <button type='button' onClick={() => go('skills')} title='查看盯梢目标'
                  className='rounded-full bg-muted/60 px-2.5 py-1 font-medium text-muted-foreground ring-1 ring-border transition-colors hover:bg-muted'>
                  盯梢进行中 {activeGoals}
                </button>
              )}
              {pendingApprovals === 0 && !(data.fmbot?.social_pending) && activeGoals === 0 && (!data.errs || errToday === 0) && (
                <span className='text-muted-foreground'>暂无待处理{data.errs ? ` · 7 日异常 ${err7}` : ''}</span>
              )}
            </div>
          </div>

          <div className='ml-auto flex items-center gap-2 self-center'>
            <Button variant='outline' size='sm' onClick={() => go('chat')}>实时聊天</Button>
            <Button variant='outline' size='sm' onClick={() => go('qq')}>发说说</Button>
            <Button variant='outline' size='sm' onClick={() => go('skills')}>技能与盯梢</Button>
          </div>
        </CardContent>
      </Card>


      <Card>
        <CardContent className='flex flex-wrap items-center gap-x-6 gap-y-2 py-3 text-[13px]'>
          <span className='inline-flex min-w-0 flex-wrap items-center gap-1.5'>
            <span className='font-medium text-muted-foreground'>主力</span>
            <span className='font-mono font-semibold'>{mainModel}</span>
            {fallback?.active
              ? <span className='rounded-full bg-amber-500/15 px-2 py-0.5 text-[11px] font-medium text-amber-700 dark:text-amber-400'>接力中 → {fallback.target || fallback.tier || '备用'}{fallback.reason ? `（${fallback.reason}）` : ''}</span>
              : <span className='rounded-full bg-emerald-500/10 px-2 py-0.5 text-[11px] font-medium text-emerald-700 dark:text-emerald-400'>未接力</span>}
          </span>
          <span className='inline-flex min-w-0 flex-wrap items-center gap-1.5'>
            <span className='font-medium text-muted-foreground'>最近实际</span>
            <span className='break-all font-mono'>{latestActual || '暂无 traces'}</span>
            {latestTrace?.created_at ? <span className='text-xs text-muted-foreground'>{relTime(latestTrace.created_at * 1000)}</span> : null}
            {latestChain.length > 1 && <span className='break-all font-mono text-xs text-muted-foreground'>链 {latestChain.join(' → ')}</span>}
          </span>
          <span className='inline-flex min-w-0 flex-wrap items-center gap-1.5'>
            <span className='font-medium text-muted-foreground'>接力链</span>
            <span className='break-all font-mono text-xs'>{relayChain.length ? relayChain.join(' → ') : '读取中…'}</span>
          </span>
          <span className='inline-flex min-w-0 flex-wrap items-center gap-1.5'>
            <span className='font-medium text-muted-foreground'>杂活</span>
            <span className='break-all font-mono text-xs'>apifuli{data.apifuli?.model ? '/' + data.apifuli.model : ''}</span>
            <span className='text-xs text-muted-foreground'>
              夜间 {data.nightly?.schedule || '—'}{nightlyTotal ? ` · 开 ${nightlyOn}/${nightlyTotal}` : ''}
              {data.nightly?.latest?.ran_at ? ` · 上次 ${String(data.nightly.latest.ran_at).slice(5, 16).replace('T', ' ')}` : ''}
              {apifuliBal ? ` · 余额 ${Number(apifuliBal.remaining ?? 0).toFixed(2)} ${apifuliBal.unit || 'USD'}` : ''}
            </span>
          </span>
        </CardContent>
      </Card>

      {goalList.length > 0 && (<div className='grid gap-4 sm:gap-5 lg:grid-cols-1'>
        {goalList.length > 0 && (
        <Card>
          <CardHeader className='flex flex-row items-center justify-between pb-2'>
            <div>
              <CardTitle className='text-base'>盯梢到期与执行结果{dueGoals.length > 0 && <Badge className='ml-2 bg-amber-500 text-white'>{dueGoals.length} 个待执行</Badge>}</CardTitle>
              <CardDescription>按上次巡检 + 间隔推算下次到期（接口：overview.watch 与 fmbot goals 合并{watch ? ` · 进行中 ${watch.active ?? 0} · 已到期 ${watch.overdue ?? 0} · 30 分钟内到期 ${watch.due_soon ?? 0}` : ''}）</CardDescription>
            </div>
            <Button variant='ghost' size='sm' onClick={() => go('skills')}>管理盯梢 →</Button>
          </CardHeader>
          <CardContent className='divide-y'>
            {goalList.length ? goalList.slice(0, 6).map((g: any) => (
              <div key={g.id} className='py-2.5'>
                <div className='flex flex-wrap items-center gap-2'>
                  <span className='min-w-0 flex-1 truncate text-sm font-medium'>{g.title || g.id}</span>
                  <Badge variant={g.status === 'active' ? 'default' : 'secondary'} className='text-[11px]'>
                    {g.status === 'active' ? `进行中 · 每 ${g.interval_min || '—'} 分钟` : g.status === 'paused' ? '已暂停' : '已结束'}
                  </Badge>
                  {g._overdue && <Badge className='bg-rose-500 text-[11px] text-white'>已到期 {relTime(g._nextDue)}</Badge>}
                  {!g._overdue && g._dueSoon && <Badge className='bg-amber-500 text-[11px] text-white'>即将到期 {relTime(g._nextDue)}</Badge>}
                  {!g._overdue && !g._dueSoon && g._nextDue > 0 && <span className='text-[11px] text-muted-foreground'>下次 {fmtTime(g._nextDue)}</span>}
                  {g.status === 'active' && !g._lastRun && <span className='text-[11px] text-amber-600'>尚未巡检</span>}
                </div>
                <div className='mt-0.5 text-xs text-muted-foreground'>上次巡检 {g._lastRun ? `${fmtTime(g._lastRun)}（${relTime(g._lastRun)}）` : '无记录'}</div>
                {g.last_result
                  ? <div className='mt-1 line-clamp-2 rounded bg-muted/40 px-2 py-1 text-xs text-muted-foreground'>执行结果：{g.last_result}</div>
                  : <div className='mt-1 text-xs text-muted-foreground'>暂无执行结果记录</div>}
              </div>
            )) : <Empty>暂无盯梢目标，去技能页新建</Empty>}
          </CardContent>
        </Card>
        )}
      </div>)}

      <div className='grid grid-cols-2 gap-3 sm:gap-4 lg:grid-cols-4'>
        {[
          { k: '群与会话', v: fmtNum(data.groups.length), s: `群 ${data.groups.filter((g: any) => g.platform !== 'private').length} · 私聊 ${data.groups.filter((g: any) => g.platform === 'private').length} · 拟人 ${(data.hl?.scopes || []).length}`, to: 'groups', icon: Users, tint: 'bg-primary/10 text-primary', links: [{ label: '群列表', to: 'groups' }, { label: '实时聊天', to: 'chat' }, { label: '历史消息', to: 'history' }] },
          { k: '7 日响应 P50', v: fmtMs(p50), s: `P90 ${fmtMs(p90)} · 模型与额度`, to: 'models', icon: Cpu, tint: 'bg-primary/10 text-primary' },
          { k: '今日消息量', v: fmtNum(todayTotal), s: `全量归档 ${fmtNum(data.msgs?.total || 0)} 条`, to: 'chat', icon: MessagesSquare, tint: 'bg-primary/10 text-primary', links: [{ label: '实时聊天', to: 'chat' }, { label: '历史检索', to: 'history' }, { label: '群日报', to: 'report' }] },
          { k: '7 日跟打成绩', v: fmtNum(data.lb?.records || 0), s: `全群均速 ${data.lb?.avg_speed ? Number(data.lb.avg_speed).toFixed(1) : '—'} 字/分`, to: 'typing', icon: Trophy, tint: 'bg-primary/10 text-primary' },
        ].map((it) => {
          const Icon = it.icon
          return (
            <Card key={it.k} onClick={() => go(it.to)} tabIndex={0} role='button' aria-label={it.k} onKeyDown={(e) => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); go(it.to) } }} className='fm-card-elevated group cursor-pointer'>
              <CardHeader className='flex flex-row items-center justify-between space-y-0 pb-1'>
                <CardTitle className='fm-stat-label text-sm font-medium text-muted-foreground'>{it.k}</CardTitle>
                <div className={cn('flex size-9 items-center justify-center rounded-lg', it.tint)}>
                  <Icon className='size-[18px]' />
                </div>
              </CardHeader>
              <CardContent>
                <div className='flex items-baseline justify-between'>
                  <div className='text-3xl font-bold tracking-tight tabular-nums lg:text-4xl'>{it.v}</div>
                  <ArrowUpRight className='size-4 text-muted-foreground/50 transition-transform group-hover:translate-x-0.5 group-hover:-translate-y-0.5 group-hover:text-primary' />
                </div>
                <p className='mt-1.5 text-[13px] text-muted-foreground'>{it.s}</p>
                  {(it as any).links && (
                <div className='mt-2 flex flex-wrap gap-1.5' onClick={(e) => e.stopPropagation()}>
                      {(it as any).links.map((l: any) => (
                      <button key={l.label} type='button' onClick={() => go(l.to)} className='rounded-full bg-muted px-2 py-0.5 text-[11px] text-muted-foreground hover:bg-muted/70 hover:text-foreground'>{l.label} →</button>
                      ))}
                </div>
                  )}
              </CardContent>
            </Card>
          )
        })}
      </div>

      <div className='grid gap-4 sm:gap-5 lg:grid-cols-7'>
        <Card className='lg:col-span-4'>
          <CardHeader className='flex flex-row items-center justify-between'>
            <div>
              <CardTitle>近 7 天群聊消息趋势</CardTitle>
              <CardDescription>累计 {fmtNum(daily.reduce((s: number, r: any) => s + (r.total || 0), 0))} 条消息</CardDescription>
            </div>
          </CardHeader>
          <CardContent className='h-52 sm:h-60 lg:h-[clamp(230px,28dvh,320px)]'>
            {daily.length ? (
            <Suspense fallback={<ChartFallback />}><MsgTrendChart daily={daily} /></Suspense>
            ) : <div className='flex h-full items-center justify-center text-sm text-muted-foreground'>暂无消息趋势数据</div>}
          </CardContent>
        </Card>

        <Card className='lg:col-span-3'>
          <CardHeader>
            <CardTitle>响应耗时分布</CardTitle>
            <CardDescription>P50 {fmtMs(p50)} · P90 {fmtMs(p90)}</CardDescription>
          </CardHeader>
          <CardContent className='h-52 sm:h-60 lg:h-[clamp(230px,28dvh,320px)]'>
            {hist.length ? (
            <Suspense fallback={<ChartFallback />}><RespHistChart hist={hist} /></Suspense>
            ) : <div className='flex h-full items-center justify-center text-sm text-muted-foreground'>暂无响应耗时数据</div>}
          </CardContent>
        </Card>
      </div>

      <div className='grid items-stretch gap-3 sm:gap-4 lg:min-h-0 lg:flex-1 lg:grid-cols-2'>
        <Card className='flex h-full min-h-0 flex-col'>
          <CardHeader className='flex flex-row items-center justify-between pb-2'>
            <CardTitle className='text-base'>最新消息</CardTitle>
            <Button variant='ghost' size='sm' onClick={() => go('chat')}>进入聊天室 →</Button>
          </CardHeader>
          <CardContent className='flex-1 divide-y divide-border/60 py-1 lg:min-h-[264px]'>
            {latestMsgs.length ? latestMsgs.map((g: any) => {
              const m = g.m
              const folded = g.items.map(scoreFold).find(Boolean) || ''
              const atFM = g.items.some(mentionsFM)
              const imgs = g.items.flatMap((x: any) => (x.images || []).map(imgSrc).filter(Boolean))
              const preview = folded || msgText(m) || (imgs.length ? `[图片 ×${imgs.length}]` : '')
              return (
              <div key={m.id} onClick={() => jumpToChat(m)} title='直达该会话这条消息'
                className={cn('flex cursor-pointer items-center gap-2.5 rounded-md px-2 py-2 transition-colors hover:bg-muted/50',
                  atFM && 'bg-amber-500/5 shadow-[inset_2px_0_0] shadow-amber-500/70')}>
                <QQAvatar id={m.is_bot ? '3471095459' : m.sender_id} name={msgSender(m)} className='size-8 shrink-0' />
                <div className='min-w-0 flex-1'>
                  <div className='flex items-center gap-1.5'>
                    <span className='truncate text-sm font-medium'>{msgSender(m)}</span>
                    <Badge variant='outline' className='max-w-36 truncate text-[11px] font-normal'>{data.groupMap[String(m.chat_id)] || (m.kind_key === 'ChatPrivate' ? '私聊' : '群聊')}</Badge>
                    {atFM && <Badge className='shrink-0 bg-amber-500 px-1.5 text-[10px] text-white'>@FM</Badge>}
                    {g.count > 1 && <span className='shrink-0 text-[11px] text-muted-foreground'>连发 {g.count} 条</span>}
                  </div>
                  <p className='mt-0.5 truncate text-[13px] text-muted-foreground'>{preview}</p>
                </div>
                {imgs.length > 0 && (
                  <span className='relative shrink-0'>
                    <img src={imgs[0]} alt='消息图片' loading='lazy' referrerPolicy='no-referrer'
                      className='size-10 rounded-md border object-cover' />
                    {imgs.length > 1 && <span className='absolute -right-1 -top-1 rounded-full bg-foreground px-1 text-[10px] font-semibold text-background'>{imgs.length}</span>}
                  </span>
                )}
                <span className='shrink-0 text-xs tabular-nums text-muted-foreground' title={fmtTime(m.recorded_at)}>{relTime(m.recorded_at)}</span>
              </div>)}) : <Empty>暂无消息</Empty>}
          </CardContent>
        </Card>

        <Card className='flex h-full min-h-0 flex-col'>
          <CardHeader className='flex flex-row items-center justify-between pb-2'>
            <CardTitle className='text-base'>待处理</CardTitle>
            <Button variant='ghost' size='sm' onClick={() => go('skills')}>技能与审批 →</Button>
          </CardHeader>
          <CardContent className='flex-1 space-y-3 overflow-y-auto py-1 lg:min-h-[264px]'>
            <div>
              <div className='mb-1 text-xs font-semibold text-muted-foreground'>待审批 {socialPending.length + approvalPending.length}</div>
              {(socialPending.length + approvalPending.length) ? (
                <div className='divide-y divide-border/60'>
                  {socialPending.slice(0, 3).map((ev: any) => (
                    <div key={`s-${ev.id}`} className='flex items-center gap-2 py-1.5'>
                      <div className='min-w-0 flex-1'>
                        <div className='truncate text-[13px] font-medium'>{ev.group_name || ev.user_name || ev.kind}{ev.simulated ? '（模拟）' : ''}</div>
                        <div className='truncate text-xs text-muted-foreground'>{ev.detail || ev.kind} · {relTime(ev.created_at)}</div>
                      </div>
                      <Button size='sm' className='h-7 shrink-0 px-2 text-xs' disabled={busyBtn === `social-${ev.id}`} onClick={() => decidePending('social', ev, true)}>批准</Button>
                      <Button size='sm' variant='outline' className='h-7 shrink-0 px-2 text-xs' disabled={busyBtn === `social-${ev.id}`} onClick={() => decidePending('social', ev, false)}>拒绝</Button>
                    </div>
                  ))}
                  {approvalPending.slice(0, 3).map((a: any) => (
                    <div key={`a-${a.id}`} className='flex items-center gap-2 py-1.5'>
                      <div className='min-w-0 flex-1'>
                        <div className='truncate text-[13px] font-medium'>{a.title}</div>
                        <div className='truncate text-xs text-muted-foreground'>{a.kind} · {relTime(a.created_at)}</div>
                      </div>
                      <Button size='sm' className='h-7 shrink-0 px-2 text-xs' disabled={busyBtn === `approval-${a.id}`} onClick={() => decidePending('approval', a, true)}>批准</Button>
                      <Button size='sm' variant='outline' className='h-7 shrink-0 px-2 text-xs' disabled={busyBtn === `approval-${a.id}`} onClick={() => decidePending('approval', a, false)}>拒绝</Button>
                    </div>
                  ))}
                </div>
              ) : <div className='py-1 text-[13px] text-muted-foreground'>暂无待审批</div>}
            </div>
            <div>
              <div className='mb-1 text-xs font-semibold text-muted-foreground'>技能失败</div>
              {skillFails.length ? skillFails.map(({ sk, fail }: any) => (
                <button key={sk.name} type='button' onClick={() => go('skills')} title='去技能页看失败轨迹'
                  className='flex w-full items-center gap-2 rounded-md px-1 py-1.5 text-left hover:bg-muted/50'>
                  <span className='shrink-0 font-mono text-[13px] font-medium text-rose-600 dark:text-rose-400'>{sk.name}</span>
                  <span className='min-w-0 flex-1 truncate text-xs text-muted-foreground'>{String(fail.error || '工具未给出具体原因').slice(0, 90)}</span>
                  <span className='shrink-0 text-xs text-muted-foreground'>{sk.last_call_at ? relTime(sk.last_call_at * 1000) : ''}</span>
                </button>
              )) : <div className='py-1 text-[13px] text-muted-foreground'>近期无技能失败</div>}
            </div>
            <div>
              <div className='mb-1 text-xs font-semibold text-muted-foreground'>慢轨迹（≥15s）</div>
              {slowTraces.length ? slowTraces.map((t: any) => (
                <button key={t.id} type='button' onClick={() => go('skills')} title='去看推理轨迹'
                  className='flex w-full items-center gap-2 rounded-md px-1 py-1.5 text-left hover:bg-muted/50'>
                  <span className={cn('shrink-0 font-mono text-[13px] tabular-nums',
                    t.duration_ms >= 180000 ? 'font-bold text-red-500' : t.duration_ms >= 60000 ? 'font-semibold text-orange-500' : 'font-semibold text-amber-500')}>{fmtMs(t.duration_ms)}</span>
                  <span className='min-w-0 flex-1 truncate text-xs text-muted-foreground'>{t.prompt || t.final_answer || '（无提示词记录）'}</span>
                  <span className='shrink-0 text-xs text-muted-foreground'>{t.created_at ? relTime(t.created_at * 1000) : ''}</span>
                </button>
              )) : <div className='py-1 text-[13px] text-muted-foreground'>近期无慢轨迹</div>}
            </div>
            <div>
              <div className='mb-1 text-xs font-semibold text-muted-foreground'>额度</div>
              <button type='button' onClick={() => go('models')} title='模型与额度' className='block w-full rounded-md px-1 py-1 text-left hover:bg-muted/50'>
                {apifuliBal && (
                  <div className='flex items-center justify-between py-0.5 text-[13px]'>
                    <span className='text-muted-foreground'>apifuli 余额</span>
                    <span className={cn('font-mono font-semibold tabular-nums',
                      Number(apifuliBal.remaining ?? 0) < 5 ? 'text-rose-500' : Number(apifuliBal.remaining ?? 0) < 20 ? 'text-amber-500' : 'text-emerald-500')}>
                      {Number(apifuliBal.remaining ?? 0).toFixed(2)} {apifuliBal.unit || 'USD'}
                    </span>
                  </div>
                )}
                {quotaBars.slice(0, 4).map((b: any, i: number) => (
                  <div key={`${b.card}-${b.label}-${i}`} className='flex items-center justify-between gap-2 py-0.5 text-[13px]'>
                    <span className='min-w-0 truncate text-muted-foreground'>{b.card} · {b.label}</span>
                    <span className={cn('shrink-0 font-mono font-semibold tabular-nums',
                      b.status === 'danger' ? 'text-rose-500' : b.status === 'warn' ? 'text-amber-500' : 'text-emerald-500')}>{b.pct_text}</span>
                  </div>
                ))}
                {!apifuliBal && !quotaBars.length && <span className='text-[13px] text-muted-foreground'>额度同步中…</span>}
              </button>
            </div>
          </CardContent>
        </Card>
      </div>

      <Sheet open={errOpen} onOpenChange={setErrOpen}>
        <SheetContent className='w-full sm:max-w-lg'>
          <SheetHeader>
            <SheetTitle>今日异常 {errToday} · 7 日 {err7}</SheetTitle>
            <SheetDescription>来自 /api/errors/stats 的最近异常记录</SheetDescription>
          </SheetHeader>
          <div className='mt-2 flex-1 divide-y divide-border/60 overflow-y-auto px-4'>
            {((data.errs?.items || data.errs?.recent || []) as any[]).slice(0, 30).map((e: any, i: number) => (
              <div key={i} className='py-3'>
                <div className='flex items-center gap-2'>
                  <Badge variant={e.component === 'slow' ? 'secondary' : 'destructive'}>{e.component || 'err'}</Badge>
                  <span className='font-mono text-xs tabular-nums text-muted-foreground'>{fmtTime(e.at)}</span>
                </div>
                <p className='mt-1 break-words text-[13px] leading-relaxed text-muted-foreground'>{e.error}</p>
              </div>
            ))}
            {(data.errs?.items || data.errs?.recent || []).length > 30 && (
              <p className='py-2 text-xs text-muted-foreground'>仅显示最近 30 条（接口最多保留 100 条），完整记录见日志与运维。</p>
            )}
            {!(data.errs?.items || data.errs?.recent || []).length && (
              <p className='py-6 text-sm text-muted-foreground'>接口未返回异常明细，可到日志与运维查看完整记录。</p>
            )}
          </div>
          <div className='border-t p-4'>
            <Button variant='outline' size='sm' className='w-full' onClick={() => { setErrOpen(false); go('ops') }}>去日志与运维看全部</Button>
          </div>
        </SheetContent>
      </Sheet>

      <Sheet open={!!doctor} onOpenChange={(o) => { if (!o) setDoctor(null) }}>
        <SheetContent>
          <SheetHeader>
            <SheetTitle>系统体检报告</SheetTitle>
            <SheetDescription>{doctor?.all_ok ? '全部检查项健康' : '存在需要关注的项目'}</SheetDescription>
          </SheetHeader>
          <div className='mt-4 divide-y overflow-y-auto px-4'>
            {(doctor?.checks || []).map((c: any, i: number) => (
              <div key={i} className='flex items-center justify-between gap-3 py-3'>
                <div className='min-w-0'>
                  <div className='text-sm font-medium'>{c.name || c.id}</div>
                  <div className='text-xs text-muted-foreground'>{c.detail || c.message || ''}</div>
                </div>
                <Badge variant={c.ok ? 'default' : 'destructive'}>{c.ok ? '正常' : '异常'}</Badge>
              </div>
            ))}
          </div>
        </SheetContent>
      </Sheet>
    </div>
  )
}

/* ── 2. 实时聊天（引用/@/大图/语音/未读/置顶/免打扰/草稿/发图/表情/重发） ── */
const EMOJIS = ['😀','😂','🥰','😎','🤔','😅','🙏','👍','👏','🎉','🔥','❤️','😭','😴','🤣','😍','🥳','😏','🙄','💪','🌹','🍺','🐱','🐶','✨','💯','🆗','❓','❗','💤']
export function ChatPage() {
  const [chats, setChats] = useState<any[]>([])
  const [hiddenCount, setHiddenCount] = useState(0)
  const [jumpTarget] = useState<any>(() => {
    try { const t = JSON.parse(sessionStorage.getItem('fm-chat-target') || 'null'); sessionStorage.removeItem('fm-chat-target'); return t } catch { return null }
  })
  const [kind, setKind] = useState<'group' | 'private'>(jumpTarget?.kind === 'private' ? 'private' : 'group')
  const [search, setSearch] = useState('')
  const [activeId, setActiveId] = useState<string>(jumpTarget?.id ? String(jumpTarget.id) : '')
  const [rows, setRows] = useState<any[]>([])
  const [localSent, setLocalSent] = useState<Record<string, any[]>>(() => {
    try { return JSON.parse(sessionStorage.getItem('fm-local-sent') || '{}') } catch { return {} }
  })
  useEffect(() => { try { sessionStorage.setItem('fm-local-sent', JSON.stringify(localSent)) } catch {} }, [localSent])
  const [drafts, setDrafts] = useState<Record<string, string>>(() => {
    try { return JSON.parse(localStorage.getItem('fm-chat-drafts') || '{}') } catch { return {} }
  })
  const draft = drafts[activeId] || ''
  const setDraft = useCallback((v: string) => {
    setDrafts((prev) => {
      const next = { ...prev }
      if (v) next[activeId] = v; else delete next[activeId]
      try { localStorage.setItem('fm-chat-drafts', JSON.stringify(next)) } catch {}
      return next
    })
  }, [activeId])
  const [readCounts, setReadCounts] = useState<Record<string, number>>(() => {
    try { return JSON.parse(localStorage.getItem('fm-chat-read') || '{}') } catch { return {} }
  })
  const [sending, setSending] = useState(false)
  const [inspectMsg, setInspectMsg] = useState<any>(null)
  const [memberNames, setMemberNames] = useState<Record<string, string>>({})
  const [mobileView, setMobileView] = useState<'list' | 'chat'>(jumpTarget?.id ? 'chat' : 'list')
  const [chatErr, setChatErr] = useState('')
  const [msgErr, setMsgErr] = useState('')
  const [hasMore, setHasMore] = useState(false)
  const [loadingMore, setLoadingMore] = useState(false)
  const [newMsgHint, setNewMsgHint] = useState(0)
  const [ctxTargetId, setCtxTargetId] = useState<string>('')
  const [ctxMode, setCtxMode] = useState(false)
  const [ctxErr, setCtxErr] = useState('')
  const ctxModeRef = useRef(false); ctxModeRef.current = ctxMode
  const [replyTo, setReplyTo] = useState<any>(null)
  const [atList, setAtList] = useState<{ qq: string; name: string }[]>([])
  const [atQuery, setAtQuery] = useState<string | null>(null)
  const [groupMembers, setGroupMembers] = useState<{ user_id: string; name: string }[]>([])
  const [pendingImage, setPendingImage] = useState<{ dataUrl: string; name: string } | null>(null)
  const [emojiOpen, setEmojiOpen] = useState(false)
  const [failed, setFailed] = useState<Record<string, any[]>>({})
  const [lightbox, setLightbox] = useState<{ imgs: string[]; i: number } | null>(null)
  const [onlyTriggered, setOnlyTriggered] = useState(false)
  const [triggeredTotal, setTriggeredTotal] = useState<number | null>(null)
  const [triggeredLoading, setTriggeredLoading] = useState(false)
  const streamRef = useRef<HTMLDivElement | null>(null)
  const streamContentRef = useRef<HTMLDivElement | null>(null)
  const rowsRef = useRef<any[]>([])
  const atBottomRef = useRef(true)
  const textareaRef = useRef<HTMLTextAreaElement | null>(null)
  const fileRef = useRef<HTMLInputElement | null>(null)
  const activeIdRef = useRef(activeId)
  activeIdRef.current = activeId
  const kindRef = useRef(kind)
  kindRef.current = kind
  const memberNamesRef = useRef(memberNames)
  memberNamesRef.current = memberNames
  const [newPrivateId, setNewPrivateId] = useState('')
  const startPrivateChat = () => {
    const uid = newPrivateId.trim()
    if (!/^\d{5,20}$/.test(uid)) { toast.error('请输入正确的 QQ 号（5–20 位数字）'); return }
    setNewPrivateId(''); setSearch('')
    setKind('private'); setActiveId(uid); setMobileView('chat')
    setChats((prev) => prev.some((c) => String(c.chat_id) === uid) ? prev
      : [{ chat_id: uid, kind: 'private', name: memberNames[uid] || uid, count: 0,
           preview: '新会话，发送第一条消息开始聊天', synthetic: true, muted: true }, ...prev])
  }

  useEffect(() => { loadMemberNames().then(setMemberNames).catch(() => {}) }, [])
  // 打开会话必须停在最新一条：贴底标记 + 内容尺寸变化（图片/链接预览
  // 异步加载撑高）时只要用户没上滑就持续贴底；上滑后不再打扰。
  const scrollToBottom = useCallback(() => {
    const el = streamRef.current
    if (el) el.scrollTop = el.scrollHeight
  }, [])
  useEffect(() => {
    if (mobileView !== 'chat') return
    atBottomRef.current = true
    const raf = requestAnimationFrame(scrollToBottom)
    const t = window.setTimeout(scrollToBottom, 120)
    return () => { cancelAnimationFrame(raf); window.clearTimeout(t) }
  }, [mobileView, activeId, scrollToBottom])
  useEffect(() => {
    const content = streamContentRef.current
    if (!content || typeof ResizeObserver === 'undefined') return
    const ro = new ResizeObserver(() => { if (atBottomRef.current) scrollToBottom() })
    ro.observe(content)
    return () => ro.disconnect()
  }, [mobileView, activeId, scrollToBottom])
  // 输入框多行增高
  useEffect(() => {
    const el = textareaRef.current
    if (el) { el.style.height = 'auto'; el.style.height = Math.min(160, Math.max(44, el.scrollHeight)) + 'px' }
  }, [draft, activeId])

  const markRead = useCallback((cid: string, count: number) => {
    setReadCounts((prev) => {
      if (prev[cid] === count) return prev
      const next = { ...prev, [cid]: count }
      try { localStorage.setItem('fm-chat-read', JSON.stringify(next)) } catch {}
      return next
    })
  }, [])

  const loadChats = useCallback(async () => {
    let res: any
    try { res = await fmGet('/api/v2/chats'); setChatErr('') }
    catch (e: any) { setChatErr(e?.message || '会话列表加载失败'); return }
    const items = res.items || []
    // 跳转/新建目标不在会话列表时合成一条会话占位，绝不回落到列表第一人
    const curId = activeIdRef.current
    if (curId && !items.some((c: any) => String(c.chat_id) === curId)) {
      items.unshift({ chat_id: curId, kind: kindRef.current, name: memberNamesRef.current[curId] || curId,
        count: 0, preview: '新会话，发送第一条消息开始聊天', synthetic: true, muted: true })
    }
    setChats(items)
    setHiddenCount(res.hidden_count || 0)
    // 首次见到会话以当前条数为已读基线，之后增量即未读；当前会话始终已读
    setReadCounts((prev) => {
      const next = { ...prev }
      let changed = false
      for (const c of items) {
        const cid = String(c.chat_id)
        if (next[cid] == null || cid === activeIdRef.current) {
          if (next[cid] !== (c.count || 0)) { next[cid] = c.count || 0; changed = true }
        }
      }
      if (changed) { try { localStorage.setItem('fm-chat-read', JSON.stringify(next)) } catch {} }
      return changed ? next : prev
    })
    setActiveId((prev) => {
      if (prev) return prev // 已有目标（含合成新会话）不回落错人
      if (window.innerWidth < 768) return '' // 手机先选会话，不自动打开
      const first = items.find((c: any) => c.kind === kind) || items[0]
      return first ? String(first.chat_id) : ''
    })
  }, [kind])
  useEffect(() => { loadChats() }, [loadChats])
  useAutoRefresh(loadChats, 30000)

  const loadMessages = useCallback(async (forceScroll = false) => {
    if (ctxModeRef.current && !forceScroll) return
    if (!activeId) { setRows([]); rowsRef.current = []; return }
    let res: any
    if (onlyTriggered) setTriggeredLoading(true)
    try { res = await fmGet(`/api/v2/messages?limit=50&offset=0&chat=${encodeURIComponent(activeId)}${onlyTriggered ? '&triggered=1' : ''}`, onlyTriggered ? 90000 : undefined); setMsgErr('') } catch (e: any) { setMsgErr(e?.message || '消息加载失败（已保留旧消息）'); return } finally { if (onlyTriggered) setTriggeredLoading(false) }
    const serverRows = (res.rows || []).slice().reverse()
    if (onlyTriggered) setTriggeredTotal(typeof res.total === 'number' ? res.total : null)
    setHasMore((res.rows || []).length >= 50 && (res.total == null || res.total > Math.max(50, rowsRef.current.length)))
    const prevIds = new Set(rowsRef.current.map((r) => String(r.id)))
    const hadRows = rowsRef.current.length > 0
    const fresh = serverRows.filter((r: any) => !prevIds.has(String(r.id))).length
    const merged = [...rowsRef.current.filter((r) => !serverRows.some((x: any) => String(x.id) === String(r.id))), ...serverRows]
      .sort((a, b) => String(a.recorded_at).localeCompare(String(b.recorded_at)))
    rowsRef.current = merged; setRows(merged)
    if (forceScroll || atBottomRef.current) {
      atBottomRef.current = true
      requestAnimationFrame(scrollToBottom)
      window.setTimeout(scrollToBottom, 120)
      setNewMsgHint(0)
    } else if (fresh > 0 && hadRows) {
      setNewMsgHint((n) => n + fresh)
    }
  }, [activeId, scrollToBottom, onlyTriggered])
  const loadEarlier = async () => {
    if (!activeId || loadingMore) return
    setLoadingMore(true)
    atBottomRef.current = false
    const el = streamRef.current; const prevH = el?.scrollHeight || 0; const prevTop = el?.scrollTop || 0
    try {
      const res: any = await fmGet(`/api/v2/messages?limit=50&offset=${rowsRef.current.length}&chat=${encodeURIComponent(activeId)}${onlyTriggered ? '&triggered=1' : ''}`)
      const older = (res.rows || []).slice().reverse()
      if (onlyTriggered && typeof res.total === 'number') setTriggeredTotal(res.total)
      setHasMore(older.length >= 50 && (res.total == null || rowsRef.current.length + older.length < res.total))
      const merged = [...older.filter((r: any) => !rowsRef.current.some((x) => String(x.id) === String(r.id))), ...rowsRef.current]
      rowsRef.current = merged; setRows(merged)
      requestAnimationFrame(() => { if (el) el.scrollTop = prevTop + (el.scrollHeight - prevH) })
      if (!older.length) toast.info('没有更早的消息了')
    } catch (e: any) { toast.error('加载更早失败：' + e.message) } finally { setLoadingMore(false) }
  }
  useEffect(() => { rowsRef.current = []; setRows([]); setTriggeredTotal(null); setNewMsgHint(0); setReplyTo(null); setAtList([]); setAtQuery(null); setPendingImage(null); atBottomRef.current = true }, [activeId])
  useEffect(() => {
    loadMessages(true)
    const t = window.setInterval(() => { if (document.visibilityState === 'visible' && !onlyTriggered) loadMessages(false) }, 5000)
    const onVis = () => { if (document.visibilityState === 'visible') loadMessages(false) }
    document.addEventListener('visibilitychange', onVis)
    return () => { window.clearInterval(t); document.removeEventListener('visibilitychange', onVis) }
  }, [loadMessages])
  // 从推理轨迹跳来：按轨迹时间定位触发消息上下文并高亮，不贴底
  useEffect(() => {
    if (!jumpTarget?.ts || !jumpTarget?.id) return
    let cancelled = false
    ;(async () => {
      try {
        const q = new URLSearchParams({
          chat: String(jumpTarget.id), around_ts: String(jumpTarget.ts),
          sender: String(jumpTarget.sender_id || ''), prompt: String(jumpTarget.prompt || ''),
          duration_ms: String(jumpTarget.duration_ms || 0), span: '25',
        })
        const res: any = await fmGet(`/api/v2/messages?${q.toString()}`, 12000)
        if (cancelled) return
        if (res?.error || !(res?.rows || []).length) {
          setCtxErr(res?.error || '未找到触发消息上下文，已打开会话最新消息')
          return
        }
        const ctxRows = [...res.rows].sort((a: any, b: any) => String(a.recorded_at).localeCompare(String(b.recorded_at)))
        ctxModeRef.current = true; setCtxMode(true)
        setCtxTargetId(String(res.target_id || ''))
        atBottomRef.current = false
        rowsRef.current = ctxRows; setRows(ctxRows)
        requestAnimationFrame(() => {
          document.getElementById('fm-trace-target')?.scrollIntoView({ block: 'center' })
          window.setTimeout(() => document.getElementById('fm-trace-target')?.scrollIntoView({ block: 'center' }), 250)
        })
      } catch (e: any) {
        if (!cancelled) setCtxErr('定位触发消息失败：' + (e?.message || '未知错误') + '，已打开会话最新消息')
      }
    })()
    return () => { cancelled = true }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])
  const exitContext = () => {
    ctxModeRef.current = false; setCtxMode(false); setCtxTargetId(''); setCtxErr('')
    rowsRef.current = []; setRows([]); atBottomRef.current = true
    void loadMessages(true)
  }
  // 群成员（@ 列表）
  useEffect(() => {
    setGroupMembers([])
    if (!activeId) return
    fmGet(`/api/v2/chats/members?chat_id=${encodeURIComponent(activeId)}`, 8000)
      .then((r) => setGroupMembers(r.members || [])).catch(() => {})
  }, [activeId])

  const unreadOf = (c: any) => {
    if (String(c.chat_id) === activeId || c.muted) return 0
    const base = readCounts[String(c.chat_id)]
    return base == null ? 0 : Math.max(0, (c.count || 0) - base)
  }
  const visibleChats = chats.filter((c) => c.kind === kind && (!search.trim() || `${c.name} ${c.chat_id} ${c.preview || ''}`.toLowerCase().includes(search.toLowerCase())))
    .sort((a, b) => Number(!!b.pinned) - Number(!!a.pinned))
  const activeChat = chats.find((c) => String(c.chat_id) === activeId)
  const groupCount = chats.filter((c) => c.kind === 'group').length
  const privateCount = chats.filter((c) => c.kind === 'private').length
  const groupUnread = chats.filter((c) => c.kind === 'group').reduce((n, c) => n + unreadOf(c), 0)
  const privateUnread = chats.filter((c) => c.kind === 'private').reduce((n, c) => n + unreadOf(c), 0)
  const groupMap = Object.fromEntries(chats.map((c) => [String(c.chat_id), c.name]))

  const parseTs = (v: any) => Date.parse(String(v || '').replace(' ', 'T').replace(/\+0000$/, 'Z'))
  const mergedRowsAll = onlyTriggered ? [...rows].sort((a, b) => (parseTs(a.recorded_at) || 0) - (parseTs(b.recorded_at) || 0)) : [...rows, ...(localSent[activeId] || []).filter((lm) => !rows.some((r) => {
    const mine = !!r.is_bot || String(r.sender_id || '') === '3471095459'
    if (!mine || String(r.body_text || '').trim() !== String(lm.body_text || '').trim()) return false
    const lt = parseTs(lm.recorded_at); const rt = parseTs(r.recorded_at)
    return Number.isFinite(lt) && Number.isFinite(rt) && Math.abs(rt - lt) <= 10 * 60 * 1000
  }))].sort((a, b) => (parseTs(a.recorded_at) || 0) - (parseTs(b.recorded_at) || 0))
  const mentionNames = { ...memberNames, ...namesFromMessages(mergedRowsAll) }
  const mergedRows = mergedRowsAll
  const toggleOnlyTriggered = () => {
    rowsRef.current = []; setRows([]); setHasMore(false); setTriggeredTotal(null)
    atBottomRef.current = true
    setOnlyTriggered((v) => !v)
  }

  const openChat = (c: any) => {
    const cid = String(c.chat_id)
    atBottomRef.current = true
    setActiveId(cid); setMobileView('chat'); markRead(cid, c.count || 0)
    if (cid === activeId) { void loadMessages(true); requestAnimationFrame(scrollToBottom) }
  }
  const onDelete = async (cid: string, name: string) => {
    if (!(await confirmAsk('删除该对话？', `将把「${name || cid}」从对话列表移除（可在底部随时恢复）。`, true))) return
    try {
      await fmPost('/api/v2/chats/delete', { chat_id: cid, action: 'hide' })
      toast.success('已删除对话')
      if (activeId === cid) { setActiveId(''); setMobileView('list') }
      await loadChats()
    } catch (e: any) { toast.error('删除失败：' + e.message) }
  }
  const togglePin = async (c: any) => {
    try {
      await fmPost('/api/v2/chats/pin', { chat_id: String(c.chat_id), pinned: !c.pinned })
      toast.success(c.pinned ? '已取消置顶' : '已置顶会话')
      await loadChats()
    } catch (e: any) { toast.error('置顶失败：' + e.message) }
  }
  const toggleMute = async (c: any) => {
    try {
      await fmPost('/api/v2/chats/mute', { chat_id: String(c.chat_id), muted: !c.muted })
      toast.success(c.muted ? '已取消免打扰' : '已开启免打扰（不再计未读角标）')
      await loadChats()
    } catch (e: any) { toast.error('免打扰设置失败：' + e.message) }
  }

  const buildPayload = (text: string, img: { dataUrl: string } | null, reply: any, ats: { qq: string; name: string }[]) => {
    let body = text
    for (const a of ats) body = body.split('@' + a.name).join(`[CQ:at,qq=${a.qq}]`)
    const payload: any = { name: 'send_message', chat_id: activeId, text: body, kind: activeChat?.kind || 'group' }
    if (reply) {
      if (reply.message_id) payload.reply_to = String(reply.message_id)
      else payload.text = `「引用 ${msgSender(reply)}：${msgText(reply, mentionNames).slice(0, 80)}」\n` + body
    }
    if (img) payload.image_base64 = img.dataUrl
    return payload
  }
  const doSend = async (payload: any, displayText: string, img: { dataUrl: string } | null) => {
    const res: any = await fmPost('/api/v2/actions/run', payload, 30000)
    if (res?.ok === false) throw new Error(res.error || '发送失败')
    if (res?.result?.ok === false) throw new Error(res.result.error || '发送失败')
    const now = Date.now()
    setLocalSent((prev) => ({
      ...prev,
      [activeId]: [...(prev[activeId] || []), { id: 'local-' + now, recorded_at: new Date(now).toISOString(), chat_id: activeId, sender_id: '3471095459', sender_username: 'FM', is_bot: 1, body_text: displayText || (img ? '[图片]' : ''), images: img ? [img.dataUrl] : [] }],
    }))
    requestAnimationFrame(() => { if (streamRef.current) streamRef.current.scrollTop = streamRef.current.scrollHeight })
    window.setTimeout(() => { void loadMessages(false) }, 900)
  }
  const onSend = async () => {
    if (!activeId || (!draft.trim() && !pendingImage) || sending) return
    const text = draft.trim()
    const img = pendingImage
    const payload = buildPayload(text, img, replyTo, atList)
    setSending(true)
    try {
      await doSend(payload, text, img)
      setDraft(''); setPendingImage(null); setReplyTo(null); setAtList([]); setEmojiOpen(false)
    } catch (e: any) {
      const item = { id: 'failed-' + Date.now(), payload, displayText: text, img, error: e.message, at: Date.now() }
      setFailed((prev) => ({ ...prev, [activeId]: [...(prev[activeId] || []), item] }))
      setDraft(''); setPendingImage(null); setReplyTo(null); setAtList([])
      toast.error('发送失败，已留在会话里可一键重发：' + e.message)
    } finally { setSending(false) }
  }
  const resend = async (item: any) => {
    if (sending) return
    setSending(true)
    try {
      await doSend(item.payload, item.displayText, item.img)
      setFailed((prev) => ({ ...prev, [activeId]: (prev[activeId] || []).filter((x) => x.id !== item.id) }))
      toast.success('重发成功')
    } catch (e: any) { toast.error('重发仍失败：' + e.message) } finally { setSending(false) }
  }
  const pickImageFile = (file: File | null | undefined) => {
    if (!file) return
    if (!file.type.startsWith('image/')) { toast.error('只能发送图片文件'); return }
    if (file.size > 9 * 1024 * 1024) { toast.error('图片过大（上限 9MB）'); return }
    const reader = new FileReader()
    reader.onload = () => setPendingImage({ dataUrl: String(reader.result || ''), name: file.name || '粘贴的图片' })
    reader.readAsDataURL(file)
  }
  // @ 候选
  const atCandidates = (() => {
    if (atQuery === null || activeChat?.kind !== 'group') return []
    const pool = groupMembers.length ? groupMembers
      : Object.entries(mentionNames).map(([user_id, name]) => ({ user_id, name }))
    const q = atQuery.toLowerCase()
    return [{ user_id: 'all', name: '全体成员' }, ...pool]
      .filter((m) => !q || m.name.toLowerCase().includes(q) || m.user_id.includes(q)).slice(0, 8)
  })()
  const onDraftChange = (v: string) => {
    setDraft(v)
    const m = v.match(/@([^\s@]*)$/)
    setAtQuery(activeChat?.kind === 'group' && m ? m[1] : null)
  }
  const pickAt = (m: { user_id: string; name: string }) => {
    setDraft(draft.replace(/@([^\s@]*)$/, '@' + m.name + ' '))
    setAtList((prev) => [...prev.filter((x) => x.qq !== m.user_id), { qq: m.user_id, name: m.name }])
    setAtQuery(null)
    textareaRef.current?.focus()
  }

  return (
    <div className='grid h-[calc(100dvh-7.75rem-env(safe-area-inset-bottom))] min-h-[380px] grid-cols-1 grid-rows-[minmax(0,1fr)] overflow-hidden rounded-xl border bg-card md:h-[calc(100svh-8.5rem)] md:min-h-[540px] md:grid-cols-[300px_1fr]'>
      <div className={cn('h-full max-h-full min-h-0 min-w-0 flex-col overflow-hidden border-b bg-muted/20 md:flex md:border-r md:border-b-0', mobileView === 'chat' ? 'hidden' : 'flex')}>
        <div className='space-y-1.5 border-b p-2'>
          <div className='flex items-center gap-1.5'>
          <div className='grid w-[132px] shrink-0 grid-cols-2 md:w-[116px] gap-0.5 rounded-lg bg-muted p-0.5'>
            <button type='button' onClick={() => { setKind('group'); if (window.innerWidth < 768) { setMobileView('list') } else { const f = chats.find((c) => c.kind === 'group'); if (f) openChat(f) } }}
              className={cn('relative rounded-md py-1 text-xs font-medium transition-colors', kind === 'group' ? 'bg-background text-foreground shadow-xs' : 'text-muted-foreground')}>
              群聊 ({groupCount}){groupUnread > 0 && <span className='ml-1 rounded-full bg-rose-500 px-1.5 py-px text-[10px] font-bold text-white'>{groupUnread > 99 ? '99+' : groupUnread}</span>}
            </button>
            <button type='button' onClick={() => { setKind('private'); if (window.innerWidth < 768) { setMobileView('list') } else { const f = chats.find((c) => c.kind === 'private'); if (f) openChat(f) } }}
              className={cn('relative rounded-md py-1 text-xs font-medium transition-colors', kind === 'private' ? 'bg-background text-foreground shadow-xs' : 'text-muted-foreground')}>
              私聊 ({privateCount}){privateUnread > 0 && <span className='ml-1 rounded-full bg-rose-500 px-1.5 py-px text-[10px] font-bold text-white'>{privateUnread > 99 ? '99+' : privateUnread}</span>}
            </button>
          </div>
          <div className='relative min-w-0 flex-1'>
            <Search className='pointer-events-none absolute top-2 left-2.5 size-3.5 text-muted-foreground' />
            <Input value={search} onChange={(e) => setSearch(e.target.value)} onKeyDown={(e) => { if (e.key === 'Escape') setSearch('') }} placeholder='搜会话…' className='h-8 min-h-8 pl-8 pr-7 text-xs' />
            {search && <button type='button' aria-label='清除搜索' className='absolute right-2 top-1 text-muted-foreground' onClick={() => setSearch('')}>×</button>}
          </div>
          </div>
          {kind === 'private' && (
            <div className='flex gap-1.5'>
              <Input value={newPrivateId} onChange={(e) => setNewPrivateId(e.target.value.replace(/[^0-9]/g, ''))}
                onKeyDown={(e) => { if (e.key === 'Enter' && !(e.nativeEvent as any).isComposing) startPrivateChat() }}
                inputMode='numeric' placeholder='QQ 号新建私聊…' className='h-8 min-h-8 flex-1 text-xs' aria-label='新建私聊 QQ 号' />
              <Button size='sm' variant='outline' className='h-8 min-h-8 shrink-0 text-xs' onClick={startPrivateChat}>新建</Button>
            </div>
          )}
        </div>
        <div className='min-h-0 flex-1 overflow-y-auto overflow-x-hidden'>
          <div className='space-y-0.5 p-2'>
            {visibleChats.map((c, ci) => {
              const showPinHead = !!c.pinned && ci === 0
              const showRestHead = !c.pinned && ci > 0 && !!visibleChats[ci - 1]?.pinned
              const cid = String(c.chat_id)
              const active = cid === activeId
              const unread = unreadOf(c)
              return (
                <div key={cid}>
                {showPinHead && <div className='px-2 pb-1 pt-1.5 text-[11px] font-semibold text-muted-foreground'>置顶</div>}
                {showRestHead && <div className='px-2 pb-1 pt-2 text-[11px] font-semibold text-muted-foreground'>全部会话</div>}
                <div onClick={() => openChat(c)} title={decodeEntities(c.name || cid)}
                  className={cn('group flex min-w-0 cursor-pointer items-center gap-2 rounded-lg px-2 py-1.5 transition-colors',
                    active ? 'bg-background shadow-xs ring-1 ring-border' : 'hover:bg-muted/60')}>
                  <span className='relative shrink-0'>
                    <QQAvatar id={cid} name={c.name} group={c.kind === 'group'} />
                    {unread > 0 && <span className='absolute -right-1.5 -top-1.5 min-w-4 rounded-full bg-rose-500 px-1 text-center text-[10px] font-bold leading-4 text-white'>{unread > 99 ? '99+' : unread}</span>}
                  </span>
                  <div className='min-w-0 flex-1'>
                    <div className='flex items-baseline justify-between gap-2'>
                      <span className={cn('flex min-w-0 items-center gap-1 truncate text-sm', unread > 0 ? 'font-bold text-foreground' : 'font-medium')}>
                        {c.pinned && <Pin className='size-3 shrink-0 text-primary' />}
                        {/* 免打扰状态不在列表行逐行挂图标（状态见会话菜单/会话头），所有会话默认免打扰 */}
                        <span className='truncate'>{highlightParts(decodeEntities(c.name || cid), search).map((part, i) => part.hit ? <mark key={i} className='fm-hit'>{part.t}</mark> : <span key={i}>{part.t}</span>)}</span>
                      </span>
                      <span className='shrink-0 text-[10px] text-muted-foreground' title={fmtTime(c.last_at)}>{relTime(c.last_at)}</span>
                    </div>
                    <div className={cn('truncate text-[11px]', unread > 0 ? 'font-semibold text-foreground/90' : 'text-muted-foreground')}>
                      {drafts[cid]
                        ? <span className='text-rose-500'>[草稿] {drafts[cid]}</span>
                        : c.preview ? `${c.preview_sender ? decodeEntities(c.preview_sender) + '：' : ''}${highlightParts(cleanPreview(c.preview, memberNames), search).map((part, i) => part.hit ? <mark key={i} className='fm-hit'>{part.t}</mark> : part.t)}` : cid}
                    </div>
                  </div>
                  {!c.synthetic && (
                    <DropdownMenu>
                      <DropdownMenuTrigger asChild>
                        <Button variant='ghost' size='icon' aria-label='会话操作' title='会话操作'
                          className='size-8 shrink-0 text-muted-foreground md:opacity-0 md:group-hover:opacity-100 md:focus-visible:opacity-100'
                          onClick={(e) => e.stopPropagation()}>
                          <MoreVertical className='size-4' />
                        </Button>
                      </DropdownMenuTrigger>
                      <DropdownMenuContent align='end' onClick={(e) => e.stopPropagation()}>
                        <DropdownMenuItem onSelect={() => togglePin(c)}>
                          {c.pinned ? <PinOff className='size-4' /> : <Pin className='size-4' />}{c.pinned ? '取消置顶' : '置顶会话'}
                        </DropdownMenuItem>
                        <DropdownMenuItem onSelect={() => toggleMute(c)}>
                          <BellOff className='size-4' />{c.muted ? '取消免打扰' : '开启免打扰'}
                        </DropdownMenuItem>
                        <DropdownMenuSeparator />
                        <DropdownMenuItem variant='destructive' onSelect={() => onDelete(cid, c.name)}>
                          <Trash2 className='size-4' />删除对话
                        </DropdownMenuItem>
                      </DropdownMenuContent>
                    </DropdownMenu>
                  )}
                </div>
                </div>
              )
            })}
            {chatErr && <div className='px-2 py-2 text-xs text-rose-500'>{chatErr} <button type='button' className='underline' onClick={() => loadChats()}>重试</button></div>}
            {!visibleChats.length && !chatErr && <Empty>{search ? '无匹配会话' : `暂无${kind === 'group' ? '群聊' : '私聊'}`}</Empty>}
          </div>
        </div>
        {hiddenCount > 0 && (
          <div className='border-t p-2'>
            <Button variant='ghost' size='sm' className='w-full text-xs text-muted-foreground'
              onClick={async () => { await fmPost('/api/v2/chats/delete', { action: 'restore_all' }); toast.success('已恢复全部对话'); loadChats() }}>
              恢复已删除的 {hiddenCount} 个对话
            </Button>
          </div>
        )}
      </div>

      <div className={cn('relative h-full max-h-full min-h-0 min-w-0 flex-col overflow-hidden bg-muted/10 md:flex', mobileView === 'list' ? 'hidden' : 'flex')}>
        <div className='fm-chat-head flex h-14 shrink-0 items-center justify-between gap-2 border-b bg-card/90 px-3 backdrop-blur-sm sm:px-4'>
          <div className='flex min-w-0 flex-1 items-center gap-2.5'>
            <Button variant='ghost' size='icon' data-mobile-back aria-label='返回会话列表'
              className='size-10 shrink-0 md:hidden' onClick={() => setMobileView('list')}>
              <ChevronLeft className='size-5' />
            </Button>
            {activeChat && <QQAvatar id={activeChat.chat_id} name={activeChat.name} group={activeChat.kind === 'group'} />}
            <div className='min-w-0 flex-1'>
              <div className='truncate whitespace-nowrap text-sm font-semibold'>{activeChat?.name || '请选择左侧会话'}</div>
              <div className='truncate whitespace-nowrap font-mono text-[11px] text-muted-foreground'>{activeId ? `${activeChat?.kind === 'private' ? 'QQ 私聊' : 'QQ 群'} ${activeId}${activeChat?.pinned ? ' · 已置顶' : ''}${activeChat?.muted ? ' · 免打扰' : ''}` : '—'}</div>
            </div>
          </div>
          <div className='flex shrink-0 items-center gap-1.5'>
            <Button variant={onlyTriggered ? 'default' : 'outline'} size='sm' className='h-9 shrink-0 whitespace-nowrap px-2 text-xs' onClick={toggleOnlyTriggered} title='只看触发 FM 的消息（@FM/喊名字/触发词/规则指令/引用回复）'>只看触发{onlyTriggered && triggeredTotal != null ? ` ${triggeredTotal}` : ''}</Button>
            {activeChat && (
              <>
                <Button variant='outline' size='sm' aria-label='置顶' className='hidden size-9 px-0 md:inline-flex' title={activeChat.pinned ? '取消置顶' : '置顶'} onClick={() => togglePin(activeChat)}>{activeChat.pinned ? <PinOff className='size-4' /> : <Pin className='size-4' />}</Button>
                <Button variant='outline' size='sm' aria-label='免打扰' className='hidden size-9 px-0 md:inline-flex' title={activeChat.muted ? '取消免打扰' : '免打扰'} onClick={() => toggleMute(activeChat)}><BellOff className='size-4' /></Button>
              </>
            )}
            <Button variant='outline' size='sm' aria-label='刷新消息' className='hidden size-9 px-0 md:inline-flex md:size-auto md:px-3' onClick={() => loadMessages(true)}><RefreshCw className='size-4 md:size-3.5' /></Button>
            {activeChat && (
              <DropdownMenu>
                <DropdownMenuTrigger asChild>
                  <Button variant='outline' size='sm' aria-label='会话操作' className='size-9 shrink-0 px-0'>
                    <MoreVertical className='size-4' />
                  </Button>
                </DropdownMenuTrigger>
                <DropdownMenuContent align='end'>
                  <DropdownMenuItem onSelect={() => togglePin(activeChat)}>
                    {activeChat.pinned ? <PinOff className='size-4' /> : <Pin className='size-4' />}{activeChat.pinned ? '取消置顶' : '置顶会话'}
                  </DropdownMenuItem>
                  <DropdownMenuItem onSelect={() => toggleMute(activeChat)}>
                    <BellOff className='size-4' />{activeChat.muted ? '取消免打扰' : '开启免打扰'}
                  </DropdownMenuItem>
                  <DropdownMenuItem onSelect={() => loadMessages(true)}>
                    <RefreshCw className='size-4' />刷新消息
                  </DropdownMenuItem>
                  <DropdownMenuSeparator />
                  <DropdownMenuItem variant='destructive' onSelect={() => onDelete(activeId, activeChat?.name || activeId)}>
                    <Trash2 className='size-4' />删除对话
                  </DropdownMenuItem>
                </DropdownMenuContent>
              </DropdownMenu>
            )}
          </div>
        </div>

        <div ref={streamRef} onScroll={(e) => { const el = e.currentTarget; atBottomRef.current = el.scrollHeight - el.scrollTop - el.clientHeight < 80; if (atBottomRef.current) setNewMsgHint(0) }}
          className='fm-chat-bg relative min-h-0 min-w-0 max-w-full flex-1 overflow-x-clip overflow-y-auto overscroll-contain p-3.5 [touch-action:pan-y] sm:p-4 md:p-5'>
          <div ref={streamContentRef} className='space-y-3.5'>
          {msgErr && <div className='rounded-lg border border-rose-500/30 bg-rose-500/5 px-3 py-2 text-xs text-rose-500'>{msgErr} <button type='button' className='underline' onClick={() => loadMessages(false)}>重试</button></div>}
          {hasMore && !ctxMode && <div className='text-center'><Button variant='outline' size='sm' disabled={loadingMore} onClick={loadEarlier}>{loadingMore ? '加载中…' : '加载更早消息'}</Button></div>}
          {onlyTriggered && <div className='text-center text-xs text-muted-foreground'>{triggeredLoading ? '正在扫描触发消息…' : `只看触发：共 ${triggeredTotal ?? mergedRows.length} 条，已加载 ${mergedRows.length} 条`}</div>}
          {ctxMode && (
            <div className='flex items-center justify-between gap-2 rounded-lg border border-primary/40 bg-primary/[0.07] px-3 py-2 text-xs'>
              <span>已定位到推理轨迹触发消息附近（高亮条），前后各 25 条</span>
              <button type='button' className='shrink-0 font-medium text-primary hover:underline' onClick={exitContext}>回到最新</button>
            </div>
          )}
          {ctxErr && !ctxMode && (
            <div className='flex items-center justify-between gap-2 rounded-lg border border-amber-500/30 bg-amber-500/5 px-3 py-2 text-xs text-amber-700 dark:text-amber-400'>
              <span>{ctxErr}</span>
              <button type='button' className='shrink-0 hover:underline' onClick={() => setCtxErr('')}>知道了</button>
            </div>
          )}
          {mergedRows.map((m, idx) => {
            const mine = !!m.is_bot || String(m.sender_id || '') === '3471095459'
            const imgs = (m.images || []).map(imgSrc).filter(Boolean)
            const txt = msgText(m, mentionNames)
            const imgOnly = !txt && imgs.length > 0 && !isRecalled(m)
            const url = txt ? firstUrl(txt) : ''
            const isCtxTarget = ctxMode && ctxTargetId && String(m.id) === ctxTargetId
            const dayKey = fmtTime(m.recorded_at).slice(0, 5)
            const prevDayKey = idx > 0 ? fmtTime(mergedRows[idx - 1].recorded_at).slice(0, 5) : ""
            return (
              <div key={m.id || idx} className="contents">
              {dayKey !== prevDayKey && <div className="py-1 text-center text-[11px] text-muted-foreground">—— {dayKey} ——</div>}
              <div id={isCtxTarget ? 'fm-trace-target' : undefined}
                className={cn('group flex w-full min-w-0 max-w-full items-start gap-2.5 rounded-xl', mine && 'flex-row-reverse', isCtxTarget && 'bg-primary/[0.08] p-2 ring-2 ring-primary/50')}>
                <QQAvatar id={mine ? '3471095459' : m.sender_id} name={msgSender(m)} className='size-9 ring-1 ring-border/70' />
                <div className={cn('flex max-w-[calc(100%-3rem)] min-w-0 flex-col gap-1 lg:max-w-[75%]', mine && 'items-end')}>
                  <div className='flex w-full min-w-0 max-w-full items-center gap-1.5 text-[11px] text-muted-foreground'>
                    <span className='min-w-0 truncate font-medium text-foreground/80'>{msgSender(m)}</span>
                    <span className='shrink-0 font-mono text-[10px] opacity-80'>{fmtTime(m.recorded_at)}</span>
                    <button type='button' className='shrink-0 rounded px-1 py-0.5 text-[11px] text-muted-foreground hover:bg-muted hover:text-foreground md:opacity-0 md:group-hover:opacity-100'
                      onClick={() => { setReplyTo(m); textareaRef.current?.focus() }}>引用</button>
                  </div>
                  {isRecalled(m) ? (
                    <RecallFold msg={m} mentionNames={mentionNames} onPreview={(list, i) => setLightbox({ imgs: list, i })} />
                  ) : (
                    <div onClick={() => setInspectMsg(m)}
                      className={cn('w-fit max-w-full cursor-pointer text-sm leading-relaxed whitespace-pre-wrap break-words [overflow-wrap:anywhere] transition-shadow hover:shadow-sm',
                        imgOnly ? '' : 'rounded-2xl border px-3.5 py-2 shadow-2xs',
                        !imgOnly && (mine ? 'rounded-tr-sm border-primary/80 bg-gradient-to-br from-primary to-indigo-600 text-primary-foreground' : 'rounded-tl-sm border-border/80 bg-card text-card-foreground'))}>
                      {txt ? <RichText text={txt} /> : (imgs.length || isVoiceMsg(m) ? null : <span className='text-muted-foreground'>[多媒体消息]</span>)}
                      {url && <LinkPreviewCard url={url} />}
                      <VoiceBubble msg={m} />
                      {imgs.length > 0 && (
                        <div className={cn('flex max-w-full flex-wrap gap-1.5', txt && 'mt-2')}>
                          {imgs.map((u: string, i: number) => (
                            <HistoryImage key={u + i} src={u} className='h-auto max-h-56 max-w-full rounded-lg border object-cover sm:max-w-60'
                              onPreview={() => setLightbox({ imgs, i })} />
                          ))}
                        </div>
                      )}
                    </div>
                  )}
                </div>
              </div>
              </div>
            )
          })}
          {(failed[activeId] || []).map((item) => (
            <div key={item.id} className='flex w-full flex-row-reverse items-start gap-2.5'>
              <QQAvatar id='3471095459' name='FM' className='size-9 ring-1 ring-border/70' />
              <div className='flex max-w-[75%] flex-col items-end gap-1'>
                <div className='rounded-2xl rounded-tr-sm border border-rose-400/60 bg-rose-500/10 px-3.5 py-2 text-sm'>
                  {item.displayText || '[图片]'}
                  {item.img && <img src={item.img.dataUrl} alt='待发图片' className='mt-2 max-h-40 rounded-lg border object-cover' />}
                </div>
                <div className='flex items-center gap-2 text-xs text-rose-500'>
                  <span>发送失败：{item.error}</span>
                  <button type='button' className='font-medium underline' disabled={sending} onClick={() => resend(item)}>一键重发</button>
                  <button type='button' className='text-muted-foreground underline' onClick={() => setFailed((prev) => ({ ...prev, [activeId]: (prev[activeId] || []).filter((x) => x.id !== item.id) }))}>删除</button>
                </div>
              </div>
            </div>
          ))}
          {!mergedRows.length && !triggeredLoading && (onlyTriggered
            ? <div className='py-10 text-center text-sm text-muted-foreground'>该会话暂无触发消息<div className='mt-2'><Button variant='outline' size='sm' onClick={toggleOnlyTriggered}>看全部消息</Button></div></div>
            : <Empty>该会话暂无消息</Empty>)}
          </div>
        </div>
        {newMsgHint > 0 && (
          <button type='button' className='absolute bottom-36 left-1/2 z-20 -translate-x-1/2 rounded-full bg-primary px-3.5 py-1.5 text-xs font-medium text-primary-foreground shadow-lg'
            onClick={() => { streamRef.current?.scrollTo({ top: streamRef.current.scrollHeight, behavior: 'smooth' }); setNewMsgHint(0); atBottomRef.current = true }}>
            {newMsgHint} 条新消息 ↓
          </button>
        )}

        <div className='fm-chat-composer relative shrink-0 border-t bg-card p-3 pb-[max(0.75rem,env(safe-area-inset-bottom))]'>
          {atCandidates.length > 0 && (
            <div className='absolute bottom-full left-3 z-20 mb-1 w-56 overflow-hidden rounded-xl border bg-popover shadow-lg'>
              <div className='border-b px-3 py-1.5 text-[11px] text-muted-foreground'>选择要 @ 的成员{groupMembers.length ? '' : '（群成员接口无数据，来自历史发言者）'}</div>
              {atCandidates.map((m) => (
                <button key={m.user_id} type='button' className='flex w-full items-center gap-2 px-3 py-2 text-left text-sm hover:bg-muted'
                  onClick={() => pickAt(m)}>
                  <QQAvatar id={m.user_id === 'all' ? '' : m.user_id} name={m.name} className='size-6' />
                  <span className='min-w-0 flex-1 truncate'>{m.name}</span>
                  <span className='font-mono text-[10px] text-muted-foreground'>{m.user_id}</span>
                </button>
              ))}
            </div>
          )}
          {replyTo && (
            <div className='mb-2 flex items-center gap-2 rounded-lg border-l-4 border-primary bg-muted/50 px-3 py-2 text-xs'>
              <span className='min-w-0 flex-1 truncate'>引用 {msgSender(replyTo)}：{msgText(replyTo, mentionNames) || '[图片/多媒体]'}{replyTo.message_id ? '' : '（无原消息 ID，将以引用文本发送）'}</span>
              <button type='button' aria-label='取消引用' className='shrink-0 text-muted-foreground' onClick={() => setReplyTo(null)}>×</button>
            </div>
          )}
          {pendingImage && (
            <div className='mb-2 flex items-center gap-2 rounded-lg bg-muted/50 px-3 py-2 text-xs'>
              <img src={pendingImage.dataUrl} alt='待发送图片' className='size-12 rounded border object-cover' />
              <span className='min-w-0 flex-1 truncate'>{pendingImage.name}（点发送后发出）</span>
              <button type='button' aria-label='移除图片' className='shrink-0 text-muted-foreground' onClick={() => setPendingImage(null)}>×</button>
            </div>
          )}
          {emojiOpen && (
            <div className='mb-2 grid grid-cols-10 gap-1 rounded-xl border bg-popover p-2 shadow-sm sm:grid-cols-10'>
              {EMOJIS.map((e) => (
                <button key={e} type='button' className='rounded p-1.5 text-xl hover:bg-muted' aria-label={'表情 ' + e}
                  onClick={() => { setDraft(draft + e); textareaRef.current?.focus() }}>{e}</button>
              ))}
            </div>
          )}
          <div className='flex items-end gap-1.5 rounded-xl border bg-background p-1.5 shadow-2xs focus-within:ring-2 focus-within:ring-primary/25'>
            <input ref={fileRef} type='file' accept='image/*' className='hidden' onChange={(e) => { pickImageFile(e.target.files?.[0]); e.target.value = '' }} />
            <Button variant='ghost' size='icon' aria-label='发送图片' title='发送图片' className='mb-0.5 size-9 shrink-0' disabled={!activeId || !activeChat} onClick={() => fileRef.current?.click()}>
              <ImagePlus className='size-5' />
            </Button>
            <Button variant='ghost' size='icon' aria-label='表情' title='表情' className='mb-0.5 size-9 shrink-0' disabled={!activeId || !activeChat} onClick={() => setEmojiOpen((v) => !v)}>
              <Smile className='size-5' />
            </Button>
            <Textarea ref={textareaRef} value={draft} onChange={(e) => onDraftChange(e.target.value)} rows={1}
              onPaste={(e) => {
                const file = Array.from(e.clipboardData?.files || []).find((f) => f.type.startsWith('image/'))
                if (file) { e.preventDefault(); pickImageFile(file); toast.info('已粘贴图片，点发送发出') }
              }}
              onKeyDown={(e) => {
                if (e.key === 'Escape') { setAtQuery(null); setEmojiOpen(false) }
                if (e.key === 'Enter' && !e.shiftKey && !isImeEnter(e) && atQuery === null) { e.preventDefault(); onSend() }
              }}
              placeholder={!activeId ? '请先选择会话' : !activeChat ? '该会话不可发送' : '发送消息…'}
              disabled={!activeId || !activeChat} className='max-h-40 min-h-[44px] resize-none overflow-y-auto border-0 bg-transparent shadow-none focus-visible:ring-0' />
            <Button onClick={onSend} disabled={!activeId || !activeChat || (!draft.trim() && !pendingImage) || sending} className='mb-0.5 shrink-0'><Send className='mr-1.5 size-3.5' />{sending ? '发送中…' : '发送'}</Button>
          </div>
        </div>
      </div>

      <MessageSheet msg={inspectMsg} groupMap={groupMap} mentionNames={mentionNames} onClose={() => setInspectMsg(null)} />
      {lightbox && <Lightbox images={lightbox.imgs} index={lightbox.i} onClose={() => setLightbox(null)} />}
    </div>
  )
}

/* ── 3. 历史消息（组合筛选/高亮/上下文/撤回筛选/导出选中） ── */
export function HistoryPage() {
  const [groups, setGroups] = useState<any[]>([])
  const savedFilters = (() => { try { return JSON.parse(localStorage.getItem('fm-history-filters') || '{}') } catch { return {} } })()
  const [chat, setChat] = useState(savedFilters.chat || '')
  const [q, setQ] = useState(savedFilters.q || '')
  const [sender, setSender] = useState(savedFilters.sender || '')
  const [dateFrom, setDateFrom] = useState(savedFilters.dateFrom || '')
  const [dateTo, setDateTo] = useState(savedFilters.dateTo || '')
  const [offset, setOffset] = useState(0)
  const [res, setRes] = useState<any>({ rows: [], total: 0 })
  const [activeMsg, setActiveMsg] = useState<any>(null)
  const [imagesOnly, setImagesOnly] = useState(!!savedFilters.imagesOnly)
  const [recallsOnly, setRecallsOnly] = useState(!!savedFilters.recallsOnly)
  const [kindFilter, setKindFilter] = useState<'all' | 'group' | 'private'>(savedFilters.kindFilter || 'all')
  const [expandedScores, setExpandedScores] = useState<Record<string, boolean>>({})
  const [loading, setLoading] = useState(false)
  const [err, setErr] = useState('')
  const [jumpPage, setJumpPage] = useState('')
  const [selected, setSelected] = useState<Record<string, any>>({})
  const [context, setContext] = useState<any>(null)
  const [contextLoading, setContextLoading] = useState(false)
  const [lightbox, setLightbox] = useState<{ imgs: string[]; i: number } | null>(null)
  const reqSeq = useRef(0)
  const [memberNames, setMemberNames] = useState<Record<string, string>>({})
  const [filtersOpen, setFiltersOpen] = useState(false)
  const limit = 30

  useEffect(() => { fmGet('/api/v2/groups').then((r) => setGroups(r.items || r.groups || [])).catch(() => {}) }, [])
  useEffect(() => { loadMemberNames().then(setMemberNames).catch(() => {}) }, [])

  const load = useCallback(async () => {
    const seq = ++reqSeq.current
    setLoading(true)
    const qs = new URLSearchParams({ limit: String(limit), offset: String(offset) })
    if (imagesOnly) qs.set('has_images', '1')
    if (recallsOnly) qs.set('recalls_only', '1')
    if (chat) qs.set('chat', chat)
    if (q.trim()) qs.set('q', q.trim())
    if (sender.trim()) qs.set('sender', sender.trim())
    if (dateFrom) qs.set('date_from', dateFrom)
    if (dateTo) qs.set('date_to', dateTo)
    if (kindFilter !== 'all') qs.set('kind', kindFilter)
    try {
      const r = await fmGet('/api/v2/messages?' + qs.toString())
      if (seq !== reqSeq.current) return
      setRes(r); setErr('')
    } catch (e: any) {
      if (seq !== reqSeq.current) return
      setErr(e?.message || '加载失败')
    } finally { if (seq === reqSeq.current) setLoading(false) }
  }, [chat, q, sender, dateFrom, dateTo, offset, imagesOnly, recallsOnly, kindFilter])
  useEffect(() => { const t = window.setTimeout(load, q || sender ? 350 : 0); return () => window.clearTimeout(t) }, [load])
  useEffect(() => {
    try { localStorage.setItem('fm-history-filters', JSON.stringify({ chat, q, sender, dateFrom, dateTo, imagesOnly, recallsOnly, kindFilter })) } catch {}
  }, [chat, q, sender, dateFrom, dateTo, imagesOnly, recallsOnly, kindFilter])
  const dateShortcut = (days: number) => {
    const fmt = (d: Date) => `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`
    const today = new Date()
    if (days === 0) { setDateFrom(fmt(today)); setDateTo(fmt(today)) }
    else if (days === 1) { const y = new Date(Date.now() - 86400000); setDateFrom(fmt(y)); setDateTo(fmt(y)) }
    else { setDateFrom(fmt(new Date(Date.now() - (days - 1) * 86400000))); setDateTo(fmt(today)) }
    setOffset(0)
  }
  const hitCount = q.trim() ? (res.rows || []).reduce((n: number, m: any) =>
    n + (msgText(m, mentionNames).toLowerCase().split(q.trim().toLowerCase()).length - 1), 0) : 0

  const groupMap = Object.fromEntries(groups.map((g) => [String(g.group_id), g.name || String(g.group_id)]))
  const mentionNames = { ...memberNames, ...namesFromMessages(res.rows || []) }
  const selectedList = Object.values(selected)
  const toggleSelect = (m: any) => setSelected((prev) => {
    const next = { ...prev }
    if (next[String(m.id)]) delete next[String(m.id)]; else next[String(m.id)] = m
    return next
  })
  const exportSelected = (format: 'txt' | 'json') => {
    if (!selectedList.length) { toast.error('先勾选要导出的消息'); return }
    const rows = [...selectedList].sort((a, b) => String(a.recorded_at).localeCompare(String(b.recorded_at)))
    const content = format === 'json'
      ? JSON.stringify(rows.map((m) => ({
          id: m.id, message_id: m.message_id || '', chat_id: m.chat_id, chat_name: groupMap[String(m.chat_id)] || '',
          sender_id: m.sender_id, sender: msgSender(m), recorded_at: m.recorded_at,
          text: msgText(m, mentionNames), recalled: isRecalled(m), images: (m.images || []).map(imgSrc).filter(Boolean),
        })), null, 2)
      : rows.map((m) => `[${fmtTime(m.recorded_at)}] [${groupMap[String(m.chat_id)] || m.chat_id}] ${msgSender(m)}${isRecalled(m) ? '（已撤回）' : ''}：${msgText(m, mentionNames)}${(m.images || []).length ? ` [图片×${m.images.length}]` : ''}`).join('\n')
    const blob = new Blob([content], { type: format === 'json' ? 'application/json' : 'text/plain;charset=utf-8' })
    const a = document.createElement('a')
    a.href = URL.createObjectURL(blob)
    a.download = `fm-history-export-${rows.length}.${format}`
    a.click()
    URL.revokeObjectURL(a.href)
    toast.success(`已导出 ${rows.length} 条选中消息`)
  }
  const openContext = async (m: any) => {
    setContext({ target: m, rows: [], error: '' })
    setContextLoading(true)
    try {
      const r: any = await fmGet(`/api/v2/messages?around=${encodeURIComponent(m.id)}&span=25`)
      setContext({ target: m, rows: r.rows || [], error: r.error || '' })
      requestAnimationFrame(() => document.getElementById('fm-context-target')?.scrollIntoView({ block: 'center' }))
    } catch (e: any) {
      setContext({ target: m, rows: [], error: e.message })
    } finally { setContextLoading(false) }
  }
  const hl = (text: string) => q.trim()
    ? highlightParts(text, q.trim()).map((part, i) => part.hit ? <mark key={i} className='fm-hit'>{part.t}</mark> : <span key={i}>{part.t}</span>)
    : text

  return (
    <div className='space-y-4'>
      <PageHeader title='历史消息' desc={`全量归档 ${fmtNum(res.total)} 条 · 按人/群/日期/关键词检索${res.note ? '；' + res.note : ''}`} />
      <Card>
        <CardContent className='grid grid-cols-2 items-center gap-3 sm:flex sm:flex-wrap'>
          <div className='relative col-span-2 flex min-w-0 gap-2.5 sm:min-w-56 sm:flex-1'>
            <div className='relative min-w-0 flex-1'>
              <Input value={q} onChange={(e) => { setQ(e.target.value); setOffset(0) }} onKeyDown={(e) => { if (e.key === 'Escape') setQ('') }} placeholder='搜索正文（自动搜）' className='w-full pr-7' />
              {q && <button type='button' aria-label='清除搜索' className='absolute right-2 top-2.5 text-muted-foreground' onClick={() => setQ('')}>×</button>}
            </div>
            <Button type='button' variant={filtersOpen ? 'default' : 'outline'} className='shrink-0 sm:hidden'
              aria-expanded={filtersOpen} onClick={() => setFiltersOpen((v) => !v)}>
              <SlidersHorizontal className='size-4' />筛选
              {(() => { const n = [chat, sender, dateFrom, dateTo, imagesOnly, recallsOnly, kindFilter !== 'all'].filter(Boolean).length
                return n ? <span className='rounded-full bg-primary/15 px-1.5 text-[11px] font-semibold'>{n}</span> : null })()}
            </Button>
          </div>
          <div className={cn('col-span-2 grid grid-cols-2 items-center gap-3 sm:contents', !filtersOpen && 'hidden sm:contents')}>
          <select value={chat} onChange={(e) => { setChat(e.target.value); setOffset(0) }} aria-label='按群/会话筛选'
            className='col-span-2 h-11 w-full min-w-0 rounded-md border bg-background px-3 text-sm sm:h-9 sm:w-auto'>
            <option value=''>全部会话</option>
            {groups.map((g) => <option key={g.group_id} value={g.group_id}>{g.name || g.group_id}</option>)}
          </select>
          <Input value={sender} onChange={(e) => { setSender(e.target.value); setOffset(0) }} placeholder='昵称或 QQ 号' className='w-full min-w-0 sm:w-40' aria-label='按发送者筛选' />
          <label className='flex min-w-0 items-center gap-1.5 text-xs text-muted-foreground'>从
            <Input type='date' value={dateFrom} onChange={(e) => { setDateFrom(e.target.value); setOffset(0) }} className='h-9 w-full min-w-0 px-2 sm:w-36' aria-label='起始日期' />
          </label>
          <label className='flex min-w-0 items-center gap-1.5 text-xs text-muted-foreground'>到
            <Input type='date' value={dateTo} onChange={(e) => { setDateTo(e.target.value); setOffset(0) }} className='h-9 w-full min-w-0 px-2 sm:w-36' aria-label='结束日期' />
          </label>
          <select value={kindFilter} onChange={(e) => { setKindFilter(e.target.value as any); setOffset(0) }} className='h-11 w-full min-w-0 rounded-md border bg-background px-2 text-sm sm:h-9 sm:w-auto' aria-label='会话类型筛选'>
            <option value='all'>全部类型</option><option value='group'>仅群聊</option><option value='private'>仅私聊</option>
          </select>
          <label className='flex min-h-11 items-center gap-2 px-1 text-sm'>
            <input type='checkbox' checked={imagesOnly} onChange={(e) => { setImagesOnly(e.target.checked); setOffset(0) }} />仅看图片
          </label>
          <label className='flex min-h-11 items-center gap-2 px-1 text-sm'>
            <input type='checkbox' checked={recallsOnly} onChange={(e) => { setRecallsOnly(e.target.checked); setOffset(0) }} />只看撤回
          </label>
          {(q || sender || chat || dateFrom || dateTo || imagesOnly || recallsOnly || kindFilter !== 'all') && (
            <Button variant='ghost' size='sm' onClick={() => { setQ(''); setSender(''); setChat(''); setDateFrom(''); setDateTo(''); setImagesOnly(false); setRecallsOnly(false); setKindFilter('all'); setOffset(0) }}>清除筛选</Button>
          )}
          <Button className='col-span-2 sm:col-span-1' onClick={() => { setOffset(0); load() }}>查询</Button>
          </div>
        </CardContent>
      </Card>
      <div className='flex flex-wrap items-center gap-1.5 text-xs'>
        <span className='text-muted-foreground'>日期快捷</span>
        {[['今天', 0], ['昨天', 1], ['近 7 天', 7], ['近 30 天', 30]].map(([label, d]: any) => (
          <Button key={label} variant='outline' size='sm' className='h-7 px-2 text-xs' onClick={() => dateShortcut(d)}>{label}</Button>
        ))}
        {q.trim() && <span className='ml-1 text-muted-foreground'>关键词「{q.trim()}」共 {fmtNum(res.total || 0)} 条 · 本页命中 {hitCount} 处</span>}
      </div>
      <div className='flex flex-wrap items-center gap-x-2.5 gap-y-2 text-[13px] sm:text-sm'>
        <label className='flex min-h-10 items-center gap-2'>
          <input type='checkbox' checked={(res.rows || []).length > 0 && (res.rows || []).every((m: any) => selected[String(m.id)])}
            onChange={(e) => setSelected((prev) => {
              const next = { ...prev }
              for (const m of res.rows || []) { if (e.target.checked) next[String(m.id)] = m; else delete next[String(m.id)] }
              return next
            })} />
          全选本页
        </label>
        {selectedList.length > 0 && (<>
          <span className='whitespace-nowrap text-muted-foreground'>已选 {selectedList.length} 条</span>
          <Button variant='outline' size='sm' className='whitespace-nowrap' onClick={() => exportSelected('txt')}>导出选中 TXT</Button>
          <Button variant='outline' size='sm' className='whitespace-nowrap' onClick={() => exportSelected('json')}>导出选中 JSON</Button>
          <Button variant='ghost' size='sm' onClick={() => setSelected({})}>清空选择</Button>
        </>)}
      </div>
      <Card>
        <CardContent className='divide-y pt-2'>
          {loading && <div className='py-6 text-center text-sm text-muted-foreground'>加载中…</div>}
          {err && !loading && <ErrorState message={err} onRetry={load} />}
          {!loading && !err && (res.rows || []).map((m: any, mi: number) => {
            const imgs = (m.images || []).map(imgSrc).filter(Boolean)
            const dayOf = (x: any) => { const d = new Date(String(x?.recorded_at || '').replace(' ', 'T').replace(/\+0000$/, 'Z')); return Number.isNaN(d.getTime()) ? '' : `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}` }
            const day = dayOf(m)
            const showDay = mi === 0 || dayOf((res.rows || [])[mi - 1]) !== day
            const scoreHit = msgText(m, mentionNames).match(/速度\s*([\d.]+)/)
            const isScore = !!scoreHit && /(击键|键准|字数|第.+段)/.test(msgText(m, mentionNames))
            const scoreOpen = !!expandedScores[String(m.id)]
            return (
              <div key={m.id}>
              {showDay && day && <div className='sticky top-0 z-10 -mx-2 bg-card/95 px-2 py-1.5 text-xs font-semibold text-muted-foreground backdrop-blur-sm'>{day}</div>}
              <div className='fm-msg-row flex items-start gap-3 rounded-md px-2 py-2.5 hover:bg-muted/40'>
                <input type='checkbox' aria-label='选择该消息' className='mt-2 shrink-0' checked={!!selected[String(m.id)]} onChange={() => toggleSelect(m)} />
                <QQAvatar id={m.is_bot ? '3471095459' : m.sender_id} name={msgSender(m)} />
                <div className='min-w-0 flex-1 cursor-pointer' onClick={() => setActiveMsg(m)}>
                  <div className='flex flex-wrap items-center gap-2'>
                    <span className='max-w-36 shrink truncate text-sm font-medium sm:max-w-28'>{hl(msgSender(m))}</span>
                    <Badge variant='outline' className='min-w-0 truncate text-[11px] font-normal'>{groupMap[String(m.chat_id)] || ((m.kind_key === 'ChatPrivate' || m.kind_key === 'ChatDirect') ? `私聊 ${m.chat_id}` : `群聊 ${m.chat_id}`)}</Badge>
                    {isRecalled(m) && <Badge variant='destructive' className='text-[11px]'>已撤回</Badge>}
                    <span className='font-mono text-xs text-muted-foreground'>{fmtTime(m.recorded_at)}</span>
                  </div>
                  {isRecalled(m) ? (
                    <div className='mt-1.5'><RecallFold msg={m} mentionNames={mentionNames} onPreview={(list, i) => setLightbox({ imgs: list, i })} /></div>
                  ) : (
                    <>
                      {isScore && !scoreOpen
                        ? <p className='mt-1 text-[13px] text-muted-foreground'>打了 {scoreHit[1]} 字/分
                            <button type='button' className='ml-2 text-xs font-medium text-primary hover:underline'
                              onClick={(e) => { e.stopPropagation(); setExpandedScores((prev) => ({ ...prev, [String(m.id)]: true })) }}>展开成绩</button></p>
                        : <p className='mt-1 break-words text-[13px] leading-relaxed text-muted-foreground'><RichText text={msgText(m, mentionNames)} q={q} /></p>}
                      <VoiceBubble msg={m} />
                      {imgs.length > 0 && (
                        <div className='mt-2 grid max-w-md grid-cols-4 gap-1.5'>
                          {imgs.slice(0, 8).map((src: string, index: number) => (
                            <span key={src + index} className='relative'>
                              <HistoryImage src={src} className='aspect-square w-full rounded border object-cover'
                                onPreview={() => setLightbox({ imgs, i: index })} />
                              {index === 7 && imgs.length > 8 && <span className='pointer-events-none absolute inset-0 flex items-center justify-center rounded bg-black/55 text-sm font-semibold text-white'>+{imgs.length - 8}</span>}
                            </span>
                          ))}
                        </div>
                      )}
                    </>
                  )}
                </div>
                <Button variant='outline' size='sm' className='shrink-0 whitespace-nowrap text-xs' onClick={() => openContext(m)}>看上下文</Button>
              </div>
              </div>
            )
          })}
          {!loading && !err && !(res.rows || []).length && <Empty>{recallsOnly ? '撤回归档里暂无匹配记录（上游只保留最近撤回，后台会持续累积）' : `无匹配消息${q ? '，试试清除关键词' : ''}`}</Empty>}
        </CardContent>
      </Card>
      <div className='flex flex-wrap items-center justify-between gap-2'>
        <Button variant='outline' size='sm' disabled={offset <= 0} onClick={() => setOffset((o) => Math.max(0, o - limit))}>上一页</Button>
        <span className='flex min-w-0 items-center gap-2 text-xs whitespace-nowrap text-muted-foreground'>
          第 {Math.floor(offset / limit) + 1} / {Math.max(1, Math.ceil((res.total || 0) / limit))} 页<span className='hidden sm:inline'> · 共 {fmtNum(res.total || 0)} 条</span>
          <Input value={jumpPage} onChange={(e) => setJumpPage(e.target.value)} placeholder='页码' className='h-8 w-[4.5rem] shrink-0 px-2 text-xs'
            onKeyDown={(e) => { if (e.key === 'Enter') { const pg = Math.max(1, Math.min(Math.max(1, Math.ceil((res.total || 0) / limit)), Number(jumpPage) || 1)); setOffset((pg - 1) * limit) } }} />
        </span>
        <Button variant='outline' size='sm' disabled={offset + limit >= (res.total || 0)} onClick={() => setOffset((o) => o + limit)}>下一页</Button>
      </div>
      <MessageSheet msg={activeMsg} groupMap={groupMap} mentionNames={mentionNames} onClose={() => setActiveMsg(null)} />
      {lightbox && <Lightbox images={lightbox.imgs} index={lightbox.i} onClose={() => setLightbox(null)} />}
      <Sheet open={!!context} onOpenChange={(o) => { if (!o) setContext(null) }}>
        <SheetContent className='w-full sm:max-w-lg'>
          <SheetHeader>
            <SheetTitle>消息上下文</SheetTitle>
            <SheetDescription>{context?.target ? `${groupMap[String(context.target.chat_id)] || context.target.chat_id} · 前后各 25 条，高亮为命中消息` : ''}</SheetDescription>
          </SheetHeader>
          <div className='mt-2 flex-1 space-y-2 overflow-y-auto px-4 pb-6'>
            {contextLoading && <div className='py-6 text-center text-sm text-muted-foreground'>加载上下文中…</div>}
            {!contextLoading && context?.error && <div className='rounded-lg border border-amber-500/30 bg-amber-500/5 px-3 py-2 text-xs text-amber-700 dark:text-amber-400'>{context.error}</div>}
            {!contextLoading && (context?.rows || []).map((m: any) => {
              const isTarget = String(m.id) === String(context.target.id)
              const imgs = (m.images || []).map(imgSrc).filter(Boolean)
              return (
                <div key={m.id} id={isTarget ? 'fm-context-target' : undefined}
                  className={cn('flex gap-2.5 rounded-lg border p-2.5', isTarget ? 'border-primary bg-primary/5 ring-1 ring-primary/40' : 'bg-card')}>
                  <QQAvatar id={m.is_bot ? '3471095459' : m.sender_id} name={msgSender(m)} className='size-8' />
                  <div className='min-w-0 flex-1'>
                    <div className='flex flex-wrap items-center gap-2 text-xs'>
                      <span className='font-medium'>{msgSender(m)}</span>
                      <span className='font-mono text-muted-foreground'>{fmtTime(m.recorded_at)}</span>
                      {isTarget && <Badge className='text-[10px]'>命中</Badge>}
                      {isRecalled(m) && <Badge variant='destructive' className='text-[10px]'>已撤回</Badge>}
                    </div>
                    {isRecalled(m)
                      ? <div className='mt-1'><RecallFold msg={m} mentionNames={mentionNames} onPreview={(list, i) => setLightbox({ imgs: list, i })} /></div>
                      : (<>
                        <div className='mt-0.5 whitespace-pre-wrap break-words text-sm'><RichText text={msgText(m, mentionNames)} q={q} /></div>
                        <VoiceBubble msg={m} />
                        {imgs.length > 0 && (
                          <div className='mt-1.5 flex flex-wrap gap-1.5'>
                            {imgs.map((u: string, i: number) => (
                              <HistoryImage key={u + i} src={u} className='h-20 w-24 rounded border object-cover' onPreview={() => setLightbox({ imgs, i })} />
                            ))}
                          </div>
                        )}
                      </>)}
                  </div>
                </div>
              )
            })}
            {!contextLoading && context && !(context.rows || []).length && !context.error && <Empty>无上下文记录</Empty>}
          </div>
        </SheetContent>
      </Sheet>
    </div>
  )
}

/* ── 4. 群日报 ── */
function DeltaBadge({ pct }: { pct: number | null | undefined }) {
  if (pct === null || pct === undefined || Number.isNaN(Number(pct))) return null
  const val = Number(pct)
  const up = val >= 0
  return (
    <span className={cn(
      'inline-flex items-center rounded px-1.5 py-0.5 font-mono text-[10px] font-semibold',
      up ? 'bg-emerald-500/10 text-emerald-600 dark:text-emerald-400' : 'bg-rose-500/10 text-rose-600 dark:text-rose-400',
    )}>
      {up ? '+' : ''}{val.toFixed(1)}% {up ? '↑' : '↓'}
    </span>
  )
}

function buildDailyShareText(d: any, targetGroupName: string): string {
  const m = d?.messages || {}
  const t = d?.typing || {}
  const c = d?.contest || {}
  const r = d?.recalls || {}
  const fm = d?.fm_work || {}
  const dig = d?.digest || (d?.digests && d.digests[0]) || null
  const lines: string[] = []
  lines.push(`📊 【${targetGroupName || d?.group_name || '群聊'} · ${d?.date || ''} 日报】`)
  lines.push(`💬 今日真人发言 ${m.total || 0} 条（${m.active_users || 0} 人活跃），FM 答疑 ${fm.replies || 0} 次，手滑撤回 ${r.total || 0} 条`)
  if (dig?.summary) {
    lines.push('')
    lines.push(`✨ 今日看点：${dig.summary}`)
  }
  if (dig?.topics?.length) {
    lines.push(`🏷 热门议题：${dig.topics.slice(0, 4).join(' ｜ ')}`)
  }
  if (t.top?.length) {
    const top3 = t.top.slice(0, 3).map((x: any, idx: number) => `${idx + 1}.${x.user_name}(${Number(x.best_speed || 0).toFixed(1)}${x.is_pb ? ' PB!' : ''})`).join('  ')
    lines.push(`⌨️ 今日速打 Top3：${top3}`)
  }
  if (c.scores > 0 && c.items?.length) {
    lines.push(`🏆 赛文热战：${c.items.slice(0, 2).map((x: any) => `${x.name}(${x.users}人·最高${Number(x.best_speed || 0).toFixed(1)})`).join('，')}`)
  }
  if (m.top_senders?.length) {
    const talks = m.top_senders.slice(0, 3).map((x: any) => `${x.sender_name}(${x.messages}条)`).join('、')
    lines.push(`🔥 活跃水友：${talks}`)
  }
  if (r.top_senders?.[0]) {
    lines.push(`🙈 今日手滑王：${r.top_senders[0].sender_name}（撤回 ${r.top_senders[0].count} 次）`)
  }
  return lines.join('\n')
}

export function ReportPage() {
  const [groups, setGroups] = useState<any[]>([])
  const [gid, setGid] = useState('')
  const [date, setDate] = useState(() => new Date(Date.now() + 8 * 3600 * 1000).toISOString().slice(0, 10))
  const [excludeBots, setExcludeBots] = useState(true)
  const [d, setD] = useState<any>(null)
  const [err, setErr] = useState('')
  const [digestBusy, setDigestBusy] = useState(false)
  const [memberDetail, setMemberDetail] = useState<any>(null)
  const [memberLoading, setMemberLoading] = useState(false)
  const [memberTitle, setMemberTitle] = useState('')
  const [sendOpen, setSendOpen] = useState(false)
  const [sendGid, setSendGid] = useState('')
  const [sendText, setSendText] = useState('')
  const [sendBusy, setSendBusy] = useState(false)
  const [sendKind, setSendKind] = useState<'group' | 'private'>('group')
  const [ownerInfo, setOwnerInfo] = useState<any>(null)
  const [simulateResult, setSimulateResult] = useState('')
  const [digestOpen, setDigestOpen] = useState(false)
  const [prevD, setPrevD] = useState<any>(null)

  useEffect(() => { fmGet('/api/v2/groups').then((r) => setGroups(r.items || r.groups || [])).catch(() => {}) }, [])

  const reqSeq = useRef(0)
  const load = useCallback(async () => {
    const seq = ++reqSeq.current
    if (!/^\d{4}-\d{2}-\d{2}$/.test(date) || Number.isNaN(Date.parse(date))) { setErr('日期格式不正确'); return }
    if (date > new Date(Date.now() + 8 * 3600 * 1000).toISOString().slice(0, 10)) { setErr('不能查看未来日期的日报'); setD(null); return }
    setErr(''); setD(null)
    try {
      const qs = new URLSearchParams({ path: '/reports/daily', date, exclude_bots: excludeBots ? '1' : '0' })
      if (gid) qs.set('group_id', gid)
      const raw: any = await fmGet('/api/v2/domain?' + qs.toString(), 20000)
      if (seq !== reqSeq.current) return
      setD(raw?.data && typeof raw.data === 'object' ? raw.data : raw)
      const prevDate = new Date(new Date(date + 'T12:00:00+08:00').getTime() - 86400000).toISOString().slice(0, 10)
      const pqs = new URLSearchParams({ path: '/reports/daily', date: prevDate, exclude_bots: excludeBots ? '1' : '0' })
      if (gid) pqs.set('group_id', gid)
      fmGet('/api/v2/domain?' + pqs.toString(), 20000)
        .then((pr: any) => { if (seq === reqSeq.current) setPrevD(pr?.data && typeof pr.data === 'object' ? pr.data : pr) })
        .catch(() => {})
    } catch (e: any) { if (seq === reqSeq.current) setErr(e.message) }
  }, [date, gid, excludeBots])
  useEffect(() => { load() }, [load])

  const onGenerateDigest = async (force = false) => {
    if (force && !(await confirmAsk('重新提炼话题？', '将覆盖已有 AI 摘要并重新调用模型。'))) return
    setDigestBusy(true)
    try {
      const res: any = await fmPost('/api/v2/reports/digest', { date, group_id: gid || undefined, force }, 70000)
      if (res?.ok === false) throw new Error(res?.error || '生成失败')
      toast.success(`已提炼 ${res?.count ?? res?.digests?.length ?? 0} 个群的今日核心话题`)
      await load()
    } catch (e: any) { toast.error('话题提炼失败：' + e.message) }
    finally { setDigestBusy(false) }
  }

  const openMember = async (senderId: string, senderName: string) => {
    if (!senderId) return
    setMemberTitle(senderName || senderId)
    setMemberDetail(null)
    setMemberLoading(true)
    try {
      const qs = new URLSearchParams({ path: '/reports/daily/member', date, sender_id: senderId })
      if (gid) qs.set('group_id', gid)
      const raw: any = await fmGet('/api/v2/domain?' + qs.toString(), 15000)
      setMemberDetail(raw?.data && typeof raw.data === 'object' ? raw.data : raw)
    } catch (e: any) {
      toast.error('加载成员明细失败：' + e.message)
      setMemberTitle('')
    } finally { setMemberLoading(false) }
  }

  const shiftDate = (days: number) => {
    const base = new Date(date + 'T12:00:00+08:00')
    base.setDate(base.getDate() + days)
    const next = base.toISOString().slice(0, 10)
    const today = new Date(Date.now() + 8 * 3600 * 1000).toISOString().slice(0, 10)
    if (next > today) { toast.info('已经是今天了'); return }
    setDate(next)
  }
  const openSendSheet = (targetKind: 'group' | 'private' = 'group') => {
    setSendKind(targetKind)
    setSimulateResult('')
    if (targetKind === 'private') {
      setSendText(buildDailyShareText(d, d?.group_name || '全部群'))
      fmGet('/api/v2/owner', 8000).then((r) => {
        setOwnerInfo(r)
        if (r?.owner_id) setSendGid(String(r.owner_id))
      }).catch((e: any) => setOwnerInfo({ ok: false, error: e.message }))
      const firstPrivate = groups.find((g) => g.platform === 'private' || g.kind === 'private')
      setSendGid(firstPrivate ? String(firstPrivate.group_id) : '')
    } else {
      const defGid = gid || (d?.messages?.by_group?.[0]?.group_id ? String(d.messages.by_group[0].group_id) : (groups.find((g) => g.platform !== 'private')?.group_id ? String(groups.find((g) => g.platform !== 'private').group_id) : ''))
      const gname = groups.find((x) => String(x.group_id) === defGid)?.name || d?.group_name || defGid
      setSendGid(defGid)
      setSendText(buildDailyShareText(d, gname))
    }
    setSendOpen(true)
  }

  const onSendReport = async (simulate = false) => {
    if (!sendGid || !sendText.trim()) return toast.error(sendKind === 'group' ? '请选择目标群并填写简报内容' : '请选择私聊对象（主人）并填写简报内容')
    const gname = groups.find((x) => String(x.group_id) === sendGid)?.name || sendGid
    if (!simulate && !(await confirmAsk(
      sendKind === 'group' ? `发送日报到「${gname}」？` : `私聊发送日报给「${gname}」？`,
      `${sendKind === 'group' ? '目标群' : '目标 QQ'} ${sendGid}，正文 ${sendText.trim().length} 字，将以 FM 身份真实发送。`))) return
    setSendBusy(true)
    try {
      const res: any = await fmPost('/api/v2/actions/run', { name: 'send_message', chat_id: sendGid, kind: sendKind, text: sendText.trim(), ...(simulate ? { dry_run: true } : {}) })
      if (simulate) {
        setSimulateResult(res?.note || '模拟完成，未真实发送')
        toast.success('模拟发送完成，未往任何群/私聊发消息')
      } else {
        toast.success(sendKind === 'group' ? '已推送群日报到 QQ 群' : '已私聊发送日报')
        setSendOpen(false)
      }
    } catch (e: any) { toast.error((simulate ? '模拟失败：' : '发送失败：') + e.message) }
    finally { setSendBusy(false) }
  }
  const onSendToGroup = () => onSendReport(false)

  const m = d?.messages || {}
  const t = d?.typing || {}
  const comp = d?.comparison || {}
  const contest = d?.contest || {}
  const aiContest = d?.ai_contest || {}
  const recalls = d?.recalls || {}
  const fmWork = d?.fm_work || {}
  const digests: any[] = d?.digests || (d?.digest ? [d.digest] : [])
  const isToday = date === new Date(Date.now() + 8 * 3600 * 1000).toISOString().slice(0, 10)
  const curHour = new Date(Date.now() + 8 * 3600 * 1000).getUTCHours()
  const hours = (m.by_hour || []).map((v: number, h: number) => ({ hour: `${String(h).padStart(2, '0')}:00`, count: v }))
    .filter((_: any, h: number) => !isToday || h <= curHour)
  const prevSameMsgs = prevD ? (prevD.messages?.by_hour || []).reduce((n: number, v: number, h: number) => n + (!isToday || h <= curHour ? Number(v || 0) : 0), 0) : null
  const sameDelta = (cur: number, prev: number | null | undefined) =>
    prev === null || prev === undefined || !prev ? null : ((cur - prev) / prev) * 100
  const topTyping = t.top || []
  const botFiltered = Number(m.bot_filtered_messages || 0)

  return (
    <div className='space-y-4'>
      <PageHeader
        title='群日报'
        desc='AI 今日话题看点、真人互动排行、赛文与破纪录追踪、FM 出工与撤回现场'
        actions={
          <div className='flex w-full flex-wrap items-center gap-2 sm:w-auto'>
            <select value={gid} onChange={(e) => setGid(e.target.value)} className='h-10 w-full min-w-0 rounded-md border bg-background px-3 text-sm sm:h-9 sm:w-auto'>
              <option value=''>全部群</option>
              {groups.filter((g) => g.platform !== 'private' && g.kind !== 'private').map((g) => <option key={g.group_id} value={g.group_id}>{g.name || g.group_id}</option>)}
            </select>
            <span className='flex w-full min-w-0 items-center gap-1.5 sm:inline-flex sm:w-auto'>
              <Button size='sm' variant='outline' className='h-9 px-2' onClick={() => shiftDate(-1)} title='前一天'>← 前一天</Button>
              <Input type='date' max={new Date(Date.now() + 8 * 3600 * 1000).toISOString().slice(0, 10)} value={date} onChange={(e) => setDate(e.target.value)} className='h-9 min-w-0 flex-1 px-2 sm:w-40 sm:flex-none' />
              <Button size='sm' variant='outline' className='h-9 px-2' disabled={date >= new Date(Date.now() + 8 * 3600 * 1000).toISOString().slice(0, 10)} onClick={() => shiftDate(1)} title='后一天'>后一天 →</Button>
              <Button size='sm' variant='ghost' className='h-9 px-2' onClick={() => setDate(new Date(Date.now() + 8 * 3600 * 1000).toISOString().slice(0, 10))}>今天</Button>
            </span>
            <Button
              size='sm'
              variant={excludeBots ? 'secondary' : 'outline'}
              className='h-9 text-xs'
              onClick={() => setExcludeBots((v) => !v)}
              title='默认过滤晴分身、人机QQ、FM等机器人播报消息'
            >
              <ShieldCheck className='mr-1.5 size-3.5 text-emerald-600' />
              {excludeBots ? `已滤机器人${botFiltered > 0 ? ` (${botFiltered})` : ''}` : '包含机器人'}
            </Button>
            <Button size='sm' variant='outline' className='h-9' onClick={load}>
              <RefreshCw className='mr-1.5 size-3.5' />刷新
            </Button>
            {d && (
              <>
                <Button size='sm' className='h-9' onClick={() => openSendSheet('group')}>
                  <Send className='mr-1.5 size-3.5' />一键发群
                </Button>
                <Button size='sm' variant='outline' className='h-9' onClick={() => openSendSheet('private')}>
                  <Send className='mr-1.5 size-3.5' />私聊主人
                </Button>
              </>
            )}
          </div>
        }
      />

      {err ? <ErrorState message={`暂无 ${date} 日报（${err}）`} onRetry={load} /> : !d ? <PageSkeleton variant='overview' /> : (
        <>
          {d.archive_start_date && date < d.archive_start_date && (
            <div className='rounded-xl border border-amber-500/30 bg-amber-500/5 px-3 py-2 text-xs text-amber-700 dark:text-amber-400'>归档起始日为 {d.archive_start_date}，更早日期无数据，数字为 0 不代表当天没人说话。</div>
          )}
          <div className='grid gap-4 sm:grid-cols-2 lg:grid-cols-4'>
            <Card>
              <CardHeader className='flex flex-row items-center justify-between pb-2'>
                <CardTitle className='text-sm font-medium text-muted-foreground'>{excludeBots ? '当日真人消息' : '当日消息总数'}</CardTitle>
                <DeltaBadge pct={prevSameMsgs !== null ? sameDelta(m.total || 0, prevSameMsgs) : comp.messages_delta_pct} />
              </CardHeader>
              <CardContent>
                <div className='text-2xl font-bold tabular-nums'>{fmtNum(m.total || 0)}</div>
                <p className='mt-1 text-xs text-muted-foreground'>
                  昨日{isToday ? '同时段' : ''} {fmtNum(prevSameMsgs !== null ? prevSameMsgs : comp.prev_messages || 0)} 条{excludeBots && botFiltered > 0 ? ` · 已剔除 bot ${fmtNum(botFiltered)} 条` : ''}
                </p>
              </CardContent>
            </Card>
            <Card>
              <CardHeader className='flex flex-row items-center justify-between pb-2'>
                <CardTitle className='text-sm font-medium text-muted-foreground'>活跃发言人数</CardTitle>
                <DeltaBadge pct={prevD ? sameDelta(m.active_users || 0, prevD.messages?.active_users) : comp.users_delta_pct} />
              </CardHeader>
              <CardContent>
                <div className='text-2xl font-bold tabular-nums'>{fmtNum(m.active_users || 0)}</div>
                <p className='mt-1 text-xs text-muted-foreground'>昨日 {fmtNum(prevD?.messages?.active_users ?? comp.prev_users ?? 0)} 人 · {d.group_name || '全部群'}</p>
              </CardContent>
            </Card>
            <Card>
              <CardHeader className='flex flex-row items-center justify-between pb-2'>
                <CardTitle className='text-sm font-medium text-muted-foreground'>跟打与赛文参与</CardTitle>
                <DeltaBadge pct={prevD ? sameDelta((t.records || 0) + (contest.scores || 0), (prevD.typing?.records || 0) + (prevD.contest?.scores || 0)) : comp.typing_delta_pct} />
              </CardHeader>
              <CardContent>
                <div className='text-2xl font-bold tabular-nums'>{fmtNum((t.records || 0) + (contest.scores || 0))}</div>
                <p className='mt-1 text-xs text-muted-foreground'>
                  跟打 {fmtNum(t.records || 0)} ({fmtNum(t.users || 0)}人) · 赛文 {fmtNum(contest.scores || 0)}{aiContest.scores ? ` · AI赛 ${aiContest.scores}` : ''}
                </p>
              </CardContent>
            </Card>
            <Card>
              <CardHeader className='flex flex-row items-center justify-between pb-2'>
                <CardTitle className='text-sm font-medium text-muted-foreground'>当日最快跟打</CardTitle>
                {Number(t.pb_count || 0) > 0 && <Badge className='h-5 bg-emerald-600 px-1.5 text-[10px]'>破PB {t.pb_count}人</Badge>}
              </CardHeader>
              <CardContent>
                <div className='text-2xl font-bold tabular-nums'>{topTyping[0] ? Number(topTyping[0].best_speed || 0).toFixed(1) : '—'}</div>
                <p className='mt-1 truncate text-xs text-muted-foreground'>
                  {topTyping[0] ? `${topTyping[0].user_name} · 均速 ${Number(topTyping[0].avg_speed || 0).toFixed(1)}` : '暂无跟打成绩'}
                </p>
              </CardContent>
            </Card>
          </div>

          <Card className='border-indigo-500/30 bg-gradient-to-br from-indigo-500/[0.04] via-background to-background'>
            <CardHeader className='flex flex-row flex-wrap items-center justify-between gap-2 pb-3'>
              <button type='button' className='flex min-w-0 items-center gap-2 text-left' onClick={() => setDigestOpen((v) => !v)}>
                <Sparkles className='size-4 shrink-0 text-indigo-500' />
                <div className='min-w-0'>
                  <CardTitle className='text-base'>AI 话题速览 {digestOpen ? '▾' : '▸'}</CardTitle>
                  <CardDescription className='truncate'>{digests.length > 0
                    ? (digestOpen ? '每天 23:59 自动生成存档，打开直接看' : String(digests[0]?.summary || '点开看今日话题'))
                    : '尚未生成 · 每天 23:59 自动生成，点开可立即生成'}</CardDescription>
                </div>
              </button>
              <Button size='sm' variant='outline' className='h-8 text-xs' disabled={digestBusy} onClick={() => onGenerateDigest(digests.length > 0)}>
                <Sparkles className={cn('mr-1.5 size-3.5', digestBusy && 'animate-spin')} />
                {digestBusy ? 'AI 提炼中…' : (digests.length > 0 ? '重新提炼' : (gid ? '提炼本群今日话题' : '提炼 Top3 活跃群'))}
              </Button>
            </CardHeader>
            {digestOpen && <CardContent>
              {digests.length > 0 ? (
                <div className={cn('grid gap-4', digests.length > 1 && 'lg:grid-cols-2')}>
                  {digests.map((dig: any) => (
                    <div key={dig.group_id} className='rounded-xl border bg-card/80 p-4 space-y-2.5'>
                      <div className='flex flex-wrap items-center justify-between gap-2'>
                        <button
                          type='button'
                          onClick={() => setGid(String(dig.group_id))}
                          className='flex min-w-0 items-center gap-2 text-left hover:underline'
                        >
                          <QQAvatar id={dig.group_id} name={dig.group_name} group />
                          <span className='min-w-0 break-words text-sm font-semibold'>{dig.group_name || dig.group_id}</span>
                        </button>
                        <div className='flex flex-wrap items-center gap-1.5'>
                          <Badge variant='outline' className='font-mono text-[10px]'>{dig.msg_count || 0} 条样板</Badge>
                          {dig.model && <Badge variant='secondary' className='font-mono text-[10px]'>{dig.model}</Badge>}
                        </div>
                      </div>
                      <p className='text-sm leading-relaxed text-foreground/90'>{dig.summary}</p>
                      {Array.isArray(dig.topics) && dig.topics.length > 0 && (
                        <div className='flex flex-wrap gap-1.5 pt-0.5'>
                          {dig.topics.map((tp: string, idx: number) => (
                            <Badge key={idx} variant='secondary' className='text-[11px] font-normal'>{tp}</Badge>
                          ))}
                        </div>
                      )}
                      {Array.isArray(dig.pending) && dig.pending.length > 0 && (
                        <div className='rounded-lg border border-amber-500/30 bg-amber-500/5 px-3 py-2 text-xs text-amber-700 dark:text-amber-300 space-y-1'>
                          <div className='font-medium'>悬而未决 / 待跟进：</div>
                          {dig.pending.map((pd: string, idx: number) => (
                            <div key={idx}>• {pd}</div>
                          ))}
                        </div>
                      )}
                    </div>
                  ))}
                </div>
              ) : (
                <div className='flex flex-col items-center justify-center gap-2 py-6 text-center text-sm text-muted-foreground'>
                  <div>{date} 尚未生成 AI 话题摘要</div>
                  <Button size='sm' disabled={digestBusy} onClick={() => onGenerateDigest(false)}>
                    <Sparkles className='mr-1.5 size-3.5' />立即生成今日话题
                  </Button>
                </div>
              )}
            </CardContent>}
          </Card>

          <div className='grid gap-4 lg:grid-cols-2'>
          <Card>
            <CardHeader className='pb-2'>
              <CardTitle className='text-base'>24 小时消息分布{isToday ? `（截至 ${String(curHour).padStart(2, '0')} 时）` : ''}</CardTitle>
              <CardDescription>{excludeBots ? '仅统计真人有效互动时段分布' : '包含机器人播报的全量消息时段分布'}</CardDescription>
            </CardHeader>
            <CardContent className='h-64'>
              <Suspense fallback={<ChartFallback />}><HoursChart hours={hours} /></Suspense>
            </CardContent>
          </Card>
            <Card>
              <CardHeader className='flex flex-row items-center justify-between pb-2'>
                <div>
                  <CardTitle className='text-base'>当日{excludeBots ? '真人' : ''}发言榜</CardTitle>
                  <CardDescription>点击成员可查看今日跨群发言明细与原文</CardDescription>
                </div>
                <Users className='size-4 text-muted-foreground' />
              </CardHeader>
              <CardContent className='divide-y'>
                {(m.top_senders || []).slice(0, 8).map((s: any, i: number) => (
                  <button
                    key={s.sender_id || i}
                    type='button'
                    onClick={() => openMember(String(s.sender_id), String(s.sender_name || s.sender_id))}
                    className='flex w-full items-center gap-2.5 py-1.5 text-left transition-colors hover:bg-muted/40 px-1.5 rounded-md'
                  >
                    <span className={cn('flex size-6 shrink-0 items-center justify-center rounded-md text-xs font-bold', i < 3 ? 'bg-primary text-primary-foreground' : 'bg-muted text-muted-foreground')}>{i + 1}</span>
                    <QQAvatar id={s.sender_id} name={s.sender_name} className='size-7' />
                    <div className='min-w-0 flex-1'>
                      <div className='truncate text-sm font-medium'>{s.sender_name || s.sender_id}</div>
                      <div className='mt-0.5 flex items-center gap-1.5'>
                        <span className='h-1 min-w-8 flex-1 overflow-hidden rounded bg-muted'><span className='block h-full rounded bg-primary/70' style={{ width: `${Math.min(100, Number(s.share_pct || 0) * 4)}%` }} /></span>
                        <span className='text-[11px] text-muted-foreground'>占 {s.share_pct ?? 0}%</span>
                      </div>
                    </div>
                    <span className='font-mono text-sm font-semibold shrink-0'>{fmtNum(s.messages)} 条</span>
                    <ArrowUpRight className='size-3.5 text-muted-foreground shrink-0' />
                  </button>
                ))}
                {(!m.top_senders || m.top_senders.length === 0) && <Empty>暂无发言数据</Empty>}
              </CardContent>
            </Card>
            <Card>
              <CardHeader className='flex flex-row items-center justify-between pb-2'>
                <div>
                  <CardTitle className='text-base'>各群活跃排行</CardTitle>
                  <CardDescription>点击群名可直接下钻切换查看单群日报</CardDescription>
                </div>
                <MessagesSquare className='size-4 text-muted-foreground' />
              </CardHeader>
              <CardContent className='divide-y'>
                {(m.by_group || []).slice(0, 8).map((g: any, i: number) => (
                  <button
                    key={g.group_id || i}
                    type='button'
                    onClick={() => setGid(String(g.group_id) === gid ? '' : String(g.group_id))}
                    className={cn(
                      'flex w-full items-center gap-2.5 py-1.5 text-left transition-colors hover:bg-muted/40 px-1.5 rounded-md',
                      String(g.group_id) === gid && 'bg-primary/5 ring-1 ring-primary/30',
                    )}
                  >
                    <span className={cn('flex size-6 shrink-0 items-center justify-center rounded-md text-xs font-bold', i < 3 ? 'bg-primary text-primary-foreground' : 'bg-muted text-muted-foreground')}>{i + 1}</span>
                    <QQAvatar id={g.group_id} name={groups.find((x) => String(x.group_id) === String(g.group_id))?.name || g.group_name} group />
                    <div className='min-w-0 flex-1'>
                      <div className='truncate text-sm font-medium'>{groups.find((x) => String(x.group_id) === String(g.group_id))?.name || (g.group_name && g.group_name !== String(g.group_id) ? g.group_name : `群聊 ${g.group_id}`)}</div>
                      <div className='mt-0.5 flex items-center gap-1.5'>
                        <span className='h-1 min-w-8 flex-1 overflow-hidden rounded bg-muted'><span className='block h-full rounded bg-emerald-500/70' style={{ width: `${m.total ? Math.min(100, (Number(g.messages || 0) / Number(m.total)) * 100) : 0}%` }} /></span>
                        <span className='text-[11px] text-muted-foreground'>{fmtNum(g.users || 0)} 人 · {m.total ? ((Number(g.messages || 0) / Number(m.total)) * 100).toFixed(1) : 0}%</span>
                      </div>
                    </div>
                    <span className='font-mono text-sm font-semibold shrink-0'>{fmtNum(g.messages)} 条</span>
                  </button>
                ))}
              </CardContent>
            </Card>
          </div>

          <div className='grid gap-4 lg:grid-cols-2'>
            <Card>
              <CardHeader className='flex flex-row items-center justify-between pb-2'>
                <div>
                  <CardTitle className='text-base'>FM 今日打工战报</CardTitle>
                  <CardDescription>今日群内答疑出工统计与最常呼唤 FM 的群友</CardDescription>
                </div>
                <Cpu className='size-4 text-muted-foreground' />
              </CardHeader>
              <CardContent className='space-y-4'>
                <div className='grid grid-cols-3 gap-2'>
                  <div className='rounded-lg border bg-muted/30 p-3'>
                    <div className='text-[11px] text-muted-foreground'>今日群内回复</div>
                    <div className='mt-0.5 font-mono text-lg font-bold'>{fmtNum(fmWork.replies || 0)} 次</div>
                  </div>
                  <div className='rounded-lg border bg-muted/30 p-3'>
                    <div className='text-[11px] text-muted-foreground'>服务活跃群</div>
                    <div className='mt-0.5 font-mono text-lg font-bold'>{fmtNum(fmWork.active_groups || 0)} 个</div>
                  </div>
                  <div className='rounded-lg border bg-muted/30 p-3'>
                    <div className='text-[11px] text-muted-foreground'>RAG 记忆召回（累计）</div>
                    <div className='mt-0.5 font-mono text-lg font-bold'>{fmtNum(fmWork.plugin_stats?.rag_hits || 0)} 次</div>
                  </div>
                </div>
                <div>
                  <div className='mb-2 text-xs font-medium text-muted-foreground'>最爱找 FM 聊天的群友 Top 5</div>
                  {(fmWork.top_askers || []).length > 0 ? (
                    <div className='divide-y'>
                      {fmWork.top_askers.map((a: any, idx: number) => (
                        <button
                          key={a.sender_id || idx}
                          type='button'
                          onClick={() => openMember(String(a.sender_id), String(a.sender_name || a.sender_id))}
                          className='flex w-full items-center gap-2.5 py-2 text-left hover:bg-muted/40 px-1 rounded'
                        >
                          <QQAvatar id={a.sender_id} name={a.sender_name} />
                          <span className='min-w-0 flex-1 truncate text-sm'>{a.sender_name || a.sender_id}</span>
                          <Badge variant='outline' className='font-mono text-xs'>{a.count} 次呼唤</Badge>
                        </button>
                      ))}
                    </div>
                  ) : <div className='text-xs text-muted-foreground py-3'>当日暂无呼唤记录</div>}
                </div>
              </CardContent>
            </Card>

            <Card>
              <CardHeader className='flex flex-row items-center justify-between pb-2'>
                <div>
                  <CardTitle className='text-base'>今日赛文战报 & 手滑撤回榜</CardTitle>
                  <CardDescription>赛文参与度与 {fmtNum(recalls.total || 0)} 条撤回现场</CardDescription>
                </div>
                <Trophy className='size-4 text-muted-foreground' />
              </CardHeader>
              <CardContent className='space-y-4'>
                {Array.isArray(contest.items) && contest.items.length > 0 ? (
                  <div className='flex flex-wrap gap-2'>
                    {contest.items.slice(0, 6).map((ct: any) => (
                      <div key={ct.key} className='rounded-lg border bg-muted/30 px-3 py-1.5 text-xs'>
                        <span className='font-semibold'>{ct.name}</span>
                        <span className='ml-1.5 text-muted-foreground font-mono'>{ct.scores}条/{ct.users}人 · 最高 {Number(ct.best_speed || 0).toFixed(1)}</span>
                      </div>
                    ))}
                  </div>
                ) : (
                  <div className='text-xs text-muted-foreground'>今日暂无正式赛文成绩（AI赛 {aiContest.scores || 0} 条）</div>
                )}

                <div className='border-t pt-3 space-y-2.5'>
                  <div className='flex items-center justify-between text-xs'>
                    <span className='font-medium text-muted-foreground'>手滑撤回排行（共 {fmtNum(recalls.total || 0)} 次）</span>
                    {d?.library?.sent > 0 && <span className='text-muted-foreground font-mono'>文库派发 {d.library.sent} 次</span>}
                  </div>
                  {(recalls.top_senders || []).length > 0 && (
                    <div className='flex flex-wrap gap-1.5'>
                      {recalls.top_senders.slice(0, 5).map((rs: any) => (
                        <button
                          key={rs.sender_id}
                          type='button'
                          onClick={() => openMember(String(rs.sender_id), String(rs.sender_name || rs.sender_id))}
                          className='inline-flex items-center gap-1 rounded-full border bg-background px-2.5 py-1 text-xs hover:bg-muted'
                        >
                          <span>{rs.sender_name || rs.sender_id}</span>
                          <span className='font-mono font-semibold text-rose-500'>×{rs.count}</span>
                        </button>
                      ))}
                    </div>
                  )}
                  {(recalls.recent || []).length > 0 ? (
                    <div className='max-h-40 space-y-1.5 overflow-y-auto pr-1 text-xs'>
                      {recalls.recent.slice(0, 8).map((rc: any, idx: number) => (
                        <div key={idx} className='rounded-md border bg-muted/20 px-2.5 py-1.5'>
                          <div className='flex items-center justify-between gap-2 text-[11px] text-muted-foreground'>
                            <span className='font-medium text-foreground/80 truncate'>{rc.sender_name} · {rc.group_name}</span>
                            <span className='font-mono shrink-0'>{rc.time_bj}</span>
                          </div>
                          <div className='mt-0.5 truncate text-foreground/90'>{rc.text}</div>
                        </div>
                      ))}
                    </div>
                  ) : <div className='text-xs text-muted-foreground'>今日风平浪静，无人手滑撤回</div>}
                </div>
              </CardContent>
            </Card>
          </div>

          <Card>
            <CardHeader className='flex flex-row items-center justify-between pb-2'>
              <div>
                <CardTitle className='text-base'>当日跟打成绩榜</CardTitle>
                <CardDescription>超越该群友历史最高瞬时速度时自动亮起「破 PB」徽章，点击成员可看详细发言</CardDescription>
              </div>
              {Number(t.pb_count || 0) > 0 && <Badge className='bg-emerald-600'>今日 {t.pb_count} 人突破 PB</Badge>}
            </CardHeader>
            <CardContent className='divide-y'>
              {topTyping.length ? topTyping.slice(0, 15).map((r: any, i: number) => (
                <button
                  key={r.user_id || i}
                  type='button'
                  onClick={() => openMember(String(r.user_id), String(r.user_name || r.user_id))}
                  className='flex w-full items-center gap-3 py-2.5 text-left transition-colors hover:bg-muted/40 px-1.5 rounded-md'
                >
                  <span className={cn('flex size-6 shrink-0 items-center justify-center rounded-md text-xs font-bold', i < 3 ? 'bg-primary text-primary-foreground' : 'bg-muted text-muted-foreground')}>{r.rank || i + 1}</span>
                  <QQAvatar id={r.user_id} name={r.user_name} />
                  <div className='min-w-0 flex-1'>
                    <div className='flex items-center gap-2'>
                      <span className='truncate text-sm font-medium'>{r.user_name || r.user_id}</span>
                      {r.is_pb && <Badge className='h-4 bg-emerald-600 px-1.5 text-[10px]'>新纪录 PB</Badge>}
                    </div>
                    <div className='text-xs text-muted-foreground'>
                      最高 {Number(r.best_speed || 0).toFixed(1)}{r.prev_best != null ? ` (前极速 ${r.prev_best})` : ''} · 键准 {Number(r.avg_accuracy || 0).toFixed(1)}% · 击键 {Number(r.avg_key_rate || 0).toFixed(2)} · {r.records || 0} 次
                    </div>
                  </div>
                  <span className='font-mono text-sm font-semibold shrink-0'>{Number(r.avg_speed || 0).toFixed(1)} 均速</span>
                </button>
              )) : <Empty>当日暂无跟打成绩</Empty>}
            </CardContent>
          </Card>
        </>
      )}

      <Sheet open={!!memberTitle} onOpenChange={(o) => { if (!o) { setMemberTitle(''); setMemberDetail(null) } }}>
        <SheetContent className='w-full sm:max-w-lg overflow-y-auto'>
          <SheetHeader>
            <SheetTitle className='flex items-center gap-2'>
              <QQAvatar id={memberDetail?.sender_id || ''} name={memberTitle} />
              <span>{memberDetail?.sender_name || memberTitle}</span>
            </SheetTitle>
            <SheetDescription>{date} 当日详情 · 共发言 {memberDetail?.total_messages ?? '…'} 条</SheetDescription>
          </SheetHeader>
          {memberLoading || !memberDetail ? (
            <div className='p-6 text-sm text-muted-foreground'>正在加载当日发言、成绩与撤回明细…</div>
          ) : (
            <div className='space-y-4 px-4 pb-6 pt-2'>
              {memberDetail.typing?.records > 0 && (
                <div className='grid grid-cols-3 gap-2 rounded-lg border bg-muted/30 p-3 text-xs'>
                  <div><div className='text-muted-foreground'>跟打次数</div><div className='font-mono font-bold text-sm'>{memberDetail.typing.records} 次</div></div>
                  <div><div className='text-muted-foreground'>今日极速 / 均速</div><div className='font-mono font-bold text-sm'>{Number(memberDetail.typing.best_speed || 0).toFixed(1)} / {Number(memberDetail.typing.avg_speed || 0).toFixed(1)}</div></div>
                  <div><div className='text-muted-foreground'>键准 / 击键</div><div className='font-mono font-bold text-sm'>{Number(memberDetail.typing.avg_accuracy || 0).toFixed(1)}% / {Number(memberDetail.typing.avg_key_rate || 0).toFixed(2)}</div></div>
                </div>
              )}
              {Array.isArray(memberDetail.groups) && memberDetail.groups.length > 0 && (
                <div className='flex flex-wrap gap-1.5'>
                  {memberDetail.groups.map((g: any) => (
                    <Badge key={g.group_id} variant='secondary' className='text-xs'>{g.group_name}: {g.messages}条</Badge>
                  ))}
                </div>
              )}
              {Array.isArray(memberDetail.recalls) && memberDetail.recalls.length > 0 && (
                <div className='rounded-lg border border-rose-500/30 bg-rose-500/5 p-3 space-y-1 text-xs'>
                  <div className='font-medium text-rose-600 dark:text-rose-400'>当日撤回 ({memberDetail.recalls.length} 条)</div>
                  {memberDetail.recalls.map((rc: any, idx: number) => (
                    <div key={idx} className='text-foreground/90'>[{rc.time_bj} {rc.group_name}] {rc.text}</div>
                  ))}
                </div>
              )}
              <div className='space-y-2'>
                <div className='text-xs font-medium text-muted-foreground'>当日代表发言（最新 25 条）</div>
                {(memberDetail.recent_messages || []).length > 0 ? (
                  <div className='space-y-2 max-h-96 overflow-y-auto pr-1'>
                    {memberDetail.recent_messages.map((rm: any, idx: number) => (
                      <div key={idx} className='rounded-lg border bg-card p-2.5 text-xs'>
                        <div className='flex items-center justify-between text-[11px] text-muted-foreground mb-1'>
                          <span>{rm.group_name}</span>
                          <span className='font-mono'>{rm.time_bj}</span>
                        </div>
                        <div className='whitespace-pre-wrap break-words text-foreground/95'>{rm.text}</div>
                      </div>
                    ))}
                  </div>
                ) : <div className='text-xs text-muted-foreground'>无纯文本发言记录</div>}
              </div>
            </div>
          )}
        </SheetContent>
      </Sheet>

      <Sheet open={sendOpen} onOpenChange={setSendOpen}>
        <SheetContent className='w-full sm:max-w-lg'>
          <SheetHeader>
            <SheetTitle>{sendKind === 'group' ? '生成并推送群日报到 QQ 群' : '私聊发送群日报给主人'}</SheetTitle>
            <SheetDescription>预览并可微调简报文案；可先模拟发送验证（不真发），确认后再真实发送</SheetDescription>
          </SheetHeader>
          <div className='space-y-4 px-4 pt-4'>
            <div className='space-y-1.5'>
              <div className='flex gap-1 rounded-lg bg-muted p-1'>
                <button type='button' onClick={() => openSendSheet('group')} className={cn('flex-1 rounded-md py-1 text-xs font-medium', sendKind === 'group' ? 'bg-background shadow-xs' : 'text-muted-foreground')}>发到群</button>
                <button type='button' onClick={() => openSendSheet('private')} className={cn('flex-1 rounded-md py-1 text-xs font-medium', sendKind === 'private' ? 'bg-background shadow-xs' : 'text-muted-foreground')}>私聊主人</button>
              </div>
              <label className='text-xs font-medium text-muted-foreground'>{sendKind === 'group' ? '发送目标群' : '私聊对象（主人优先自动识别，可手动改选）'}</label>
              {sendKind === 'private' && ownerInfo && !ownerInfo.owner_id && (
                <div className='rounded-lg border border-amber-500/30 bg-amber-500/5 px-3 py-2 text-xs text-amber-700 dark:text-amber-400'>
                  未能从 fmbot 配置自动识别主人 QQ{ownerInfo.error ? `（${ownerInfo.error}）` : ''}，请在下方手动选择主人私聊。
                </div>
              )}
              {sendKind === 'private' && ownerInfo?.owner_id && (
                <div className='text-xs text-muted-foreground'>已识别主人 QQ：{ownerInfo.owner_id}</div>
              )}
              <select
                value={sendGid}
                onChange={(e) => {
                  const v = e.target.value
                  setSendGid(v)
                  if (sendKind === 'group') {
                    const gn = groups.find((x) => String(x.group_id) === v)?.name || v
                    setSendText(buildDailyShareText(d, gn))
                  }
                }}
                className='h-9 w-full rounded-md border bg-background px-3 text-sm'
              >
                <option value=''>{sendKind === 'group' ? '请选择目标群' : '请选择私聊对象'}</option>
                {groups.filter((g) => sendKind === 'group' ? (g.platform !== 'private' && g.kind !== 'private') : (g.platform === 'private' || g.kind === 'private'))
                  .map((g) => <option key={g.group_id} value={g.group_id}>{g.name || g.group_id} ({g.group_id}){ownerInfo?.owner_id && String(g.group_id) === String(ownerInfo.owner_id) ? ' · 主人' : ''}</option>)}
                {sendKind === 'private' && ownerInfo?.owner_id && !groups.some((g) => String(g.group_id) === String(ownerInfo.owner_id)) && (
                  <option value={ownerInfo.owner_id}>主人 ({ownerInfo.owner_id})</option>
                )}
              </select>
            </div>
            <div className='space-y-1.5'>
              <label className='text-xs font-medium text-muted-foreground'>简报内容预览</label>
              <Textarea value={sendText} onChange={(e) => setSendText(e.target.value)} rows={12} className='font-sans text-sm leading-relaxed' />
            </div>
            {simulateResult && <div className='rounded-lg border border-emerald-500/30 bg-emerald-500/5 px-3 py-2 text-xs text-emerald-700 dark:text-emerald-400'>{simulateResult}</div>}
            <div className='flex flex-wrap justify-end gap-2'>
              <Button variant='outline' onClick={() => setSendOpen(false)}>取消</Button>
              <Button variant='outline' disabled={sendBusy || !sendGid} onClick={() => onSendReport(true)}>模拟发送（不真发）</Button>
              <Button disabled={sendBusy || !sendGid} onClick={onSendToGroup}>
                <Send className='mr-1.5 size-3.5' />{sendBusy ? '发送中…' : sendKind === 'group' ? '确认发送到 QQ 群' : '确认私聊发送'}
              </Button>
            </div>
          </div>
        </SheetContent>
      </Sheet>
    </div>
  )
}
