import { useEffect, useRef, useState } from 'react'
import { Button } from '@/components/ui/button'

// 前端版本更新检测：构建时注入 build id，并生成 /static/version.json。
// 审计结论（2026-12-11，旧版为何可能停在旧界面）：
// 1) 旧版首查延迟 4s、节流 60s 且“尝试即占用节流”：切后台/锁屏期间的
//    定时器或失败请求会把节流占满，回到前台 visibility/focus 触发的检查
//    被吞，之后要等 5 分钟定时器（iOS Edge 后台定时器还会被挂起）。
// 2) iOS Edge 从 bfcache 恢复页面不一定触发 focus，旧版没监听 pageshow。
// 3) 草稿判定是“页面上任意 textarea 非空”：配置/人设等编辑器预填内容
//    永远算草稿，永不自动刷新；聊天草稿其实已落 localStorage，刷新不丢。
// 4) sessionStorage 防循环无过期：第一次 reload 若被浏览器缓存喂了旧
//    index.html，本会话内永远只剩横幅（且横幅贴底被手机底栏压住一半）。
// 修法：挂载即查 + pageshow/visibility/focus/online 触发 + 可见时 60s
// 轮询；节流只记成功检查；草稿只认“本页挂载后用户真的改过的 textarea”
// （切页即失效，因为 SPA 切页本就丢弃未保存编辑）；防循环带时间戳，
// 2 分钟后允许重试；刷新走带 build 参数的地址穿透 index.html 缓存，
// 新版挂载后把参数从地址栏抹掉；横幅抬到底栏上方。
const ATTEMPT_KEY = 'fm-reloaded-for'
const ATTEMPT_TTL = 2 * 60_000

function hardReload(build: string) {
  try {
    sessionStorage.setItem(ATTEMPT_KEY, JSON.stringify({ build, at: Date.now() }))
  } catch { /* ignore */ }
  const url = new URL(window.location.href)
  url.searchParams.set('_fmv', build)
  window.location.replace(url.toString())
}

export function UpdateChecker() {
  const [newBuild, setNewBuild] = useState('')
  const lastOkCheck = useRef(0)
  const checking = useRef(false)
  const dirtyTextarea = useRef(false)

  useEffect(() => {
    const current = typeof __FM_BUILD_ID__ !== 'undefined' ? __FM_BUILD_ID__ : ''
    if (!current || current === 'dev') return
    ;(window as any).__FM_BUILD_ID__ = current
    // 抹掉硬刷新带来的 _fmv 参数，保持地址干净（hash 路由不受影响）
    try {
      const url = new URL(window.location.href)
      if (url.searchParams.has('_fmv')) {
        url.searchParams.delete('_fmv')
        window.history.replaceState(null, '', url.toString())
      }
    } catch { /* ignore */ }
    let stopped = false

    const onInput = (e: Event) => {
      const t = e.target as HTMLElement | null
      if (t && t.tagName === 'TEXTAREA') dirtyTextarea.current = true
    }
    const onHash = () => { dirtyTextarea.current = false }
    document.addEventListener('input', onInput, true)
    window.addEventListener('hashchange', onHash)

    const check = async (force = false) => {
      if (stopped || checking.current) return
      const now = Date.now()
      if (!force && now - lastOkCheck.current < 15_000) return
      checking.current = true
      try {
        const res = await fetch('/static/version.json?t=' + now, { cache: 'no-store' })
        if (!res.ok) return
        const data = await res.json().catch(() => null)
        const serverBuild = String(data?.buildId || '')
        if (!serverBuild) return
        lastOkCheck.current = Date.now()
        if (stopped || serverBuild === current) return
        let attemptedAt = 0
        try {
          const raw = sessionStorage.getItem(ATTEMPT_KEY) || ''
          const parsed = JSON.parse(raw)
          if (parsed && parsed.build === serverBuild) attemptedAt = Number(parsed.at) || 0
          else if (raw === serverBuild) attemptedAt = now // 旧版写入的裸字符串：视为刚试过
        } catch { /* ignore */ }
        const recentlyAttempted = attemptedAt > 0 && now - attemptedAt < ATTEMPT_TTL
        if (!dirtyTextarea.current && !recentlyAttempted) {
          hardReload(serverBuild)
          return
        }
        setNewBuild(serverBuild)
      } catch { /* 网络抖动静默；不占节流，下次触发立即重试 */ }
      finally { checking.current = false }
    }

    const onVisible = () => { if (document.visibilityState === 'visible') check(true) }
    const onPageShow = () => check(true)
    const first = window.setTimeout(() => check(true), 300)
    const timer = window.setInterval(() => {
      if (document.visibilityState === 'visible') check()
    }, 60_000)
    document.addEventListener('visibilitychange', onVisible)
    window.addEventListener('focus', onVisible)
    window.addEventListener('pageshow', onPageShow)
    window.addEventListener('online', onPageShow)
    return () => {
      stopped = true
      window.clearTimeout(first)
      window.clearInterval(timer)
      document.removeEventListener('visibilitychange', onVisible)
      document.removeEventListener('input', onInput, true)
      window.removeEventListener('focus', onVisible)
      window.removeEventListener('pageshow', onPageShow)
      window.removeEventListener('online', onPageShow)
      window.removeEventListener('hashchange', onHash)
    }
  }, [])

  if (!newBuild) return null
  return (
    <div className='fixed inset-x-3 bottom-[calc(3.75rem+env(safe-area-inset-bottom))] z-50 mx-auto flex max-w-md items-center gap-3 rounded-xl border bg-card p-3 shadow-lg md:inset-x-auto md:right-4 md:bottom-4'>
      <div className='min-w-0 flex-1 text-sm'>
        <div className='font-medium'>后台已更新</div>
        <div className='text-xs text-muted-foreground'>刷新后使用新版界面，未保存的编辑请先保存。</div>
      </div>
      <Button size='sm' className='shrink-0' onClick={() => hardReload(newBuild)}>立即刷新</Button>
    </div>
  )
}
