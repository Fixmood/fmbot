export async function fmReq<T = any>(
  method: 'GET' | 'POST' | 'DELETE',
  url: string,
  body?: unknown,
  timeout = 25000
): Promise<T> {
  const ctrl = new AbortController()
  const timer = window.setTimeout(() => ctrl.abort(), timeout)
  try {
    const res = await fetch(url, {
      method,
      credentials: 'same-origin',
      headers: {
        Accept: 'application/json',
        ...(body !== undefined ? { 'Content-Type': 'application/json' } : {}),
      },
      body: body !== undefined ? JSON.stringify(body) : undefined,
      signal: ctrl.signal,
    })
    if (res.status === 401) {
      window.location.href = '/login'
      throw new Error('登录已过期')
    }
    const text = await res.text()
    let data: any = {}
    try {
      data = text ? JSON.parse(text) : {}
    } catch {
      data = { raw: text }
    }
    if (!res.ok || (data && data.ok === false)) {
      throw new Error(data?.error || data?.message || `HTTP ${res.status}`)
    }
    if (data && data.data !== undefined && Object.keys(data).length <= 3) {
      return data.data as T
    }
    return data as T
  } finally {
    window.clearTimeout(timer)
  }
}

export const fmGet = <T = any>(url: string, timeout?: number) =>
  fmReq<T>('GET', url, undefined, timeout)

export const fmPost = <T = any>(url: string, body?: unknown, timeout?: number) =>
  fmReq<T>('POST', url, body, timeout)

export const fmDelete = <T = any>(url: string, timeout?: number) =>
  fmReq<T>('DELETE', url, undefined, timeout)

export function qqAvatarUrl(id?: string | number | null, isGroup = false): string {
  const s = String(id ?? '').trim()
  if (!/^\d{5,13}$/.test(s)) return ''
  return isGroup
    ? `https://p.qlogo.cn/gh/${s}/${s}/100`
    : `https://q1.qlogo.cn/g?b=qq&nk=${s}&s=100`
}

export function fmtTime(v?: string | number | null): string {
  if (!v) return '—'
  const d =
    typeof v === 'number'
      ? new Date(v < 1e12 ? v * 1000 : v)
      : new Date(String(v).replace(' ', 'T').replace(/\+0000$/, 'Z'))
  if (Number.isNaN(d.getTime())) return String(v).slice(0, 19)
  const p = (n: number) => String(n).padStart(2, '0')
  return `${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`
}

export function fmtNum(n?: number | string | null): string {
  if (n == null || Number.isNaN(Number(n))) return '—'
  return Number(n).toLocaleString('zh-CN')
}

export function fmtMs(ms?: number | string | null): string {
  const v = Number(ms)
  if (!Number.isFinite(v) || v <= 0) return '—'
  return v >= 1000 ? `${(v / 1000).toFixed(1)}s` : `${Math.round(v)}ms`
}

export function imgSrc(item: any): string {
  if (!item) return ''
  if (typeof item === 'string') return item
  return item.src || item.url || (item.id ? `/api/v2/media?id=${encodeURIComponent(item.id)}` : '')
}

/* ── unified-fix shared helpers ── */
export function decodeEntities(v?: string | null): string {
  let s = String(v ?? '')
  if (!s.includes('&')) return s
  try {
    const ta = document.createElement('textarea')
    ta.innerHTML = s
    s = ta.value
    if (s.includes('&amp;') || s.includes('&#')) { ta.innerHTML = s; s = ta.value }
  } catch { /* keep raw */ }
  return s
}

export function relTime(v?: string | number | null): string {
  if (!v) return '—'
  const t = typeof v === 'number' ? (v < 1e12 ? v * 1000 : v) : new Date(String(v).replace(' ', 'T')).getTime()
  if (!Number.isFinite(t)) return fmtTime(v as any)
  const diff = Date.now() - t
  if (diff < 60_000) return '刚刚'
  if (diff < 3600_000) return `${Math.floor(diff / 60_000)} 分钟前`
  if (diff < 86400_000) return `${Math.floor(diff / 3600_000)} 小时前`
  if (diff < 7 * 86400_000) return `${Math.floor(diff / 86400_000)} 天前`
  return fmtTime(v as any)
}

export async function copyText(text: string): Promise<boolean> {
  try {
    await navigator.clipboard.writeText(text)
    return true
  } catch {
    try {
      const ta = document.createElement('textarea')
      ta.value = text
      ta.style.position = 'fixed'; ta.style.opacity = '0'
      document.body.appendChild(ta); ta.select()
      const ok = document.execCommand('copy')
      ta.remove()
      return ok
    } catch { return false }
  }
}

export function isImeEnter(e: any): boolean {
  return e?.key === 'Enter' && (e.isComposing || e.nativeEvent?.isComposing || e.keyCode === 229)
}

export function highlightParts(text: string, q: string): { t: string; hit: boolean }[] {
  const query = q.trim()
  if (!query) return [{ t: text, hit: false }]
  const lower = text.toLowerCase(); const ql = query.toLowerCase()
  const out: { t: string; hit: boolean }[] = []
  let i = 0
  while (i < text.length) {
    const idx = lower.indexOf(ql, i)
    if (idx < 0) { out.push({ t: text.slice(i), hit: false }); break }
    if (idx > i) out.push({ t: text.slice(i, idx), hit: false })
    out.push({ t: text.slice(idx, idx + query.length), hit: true })
    i = idx + query.length
  }
  return out.length ? out : [{ t: text, hit: false }]
}
