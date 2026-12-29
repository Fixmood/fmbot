import { useCallback, useEffect, useState } from 'react'
import { toast } from 'sonner'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card'
import { Input } from '@/components/ui/input'
import { Switch } from '@/components/ui/switch'
import { Textarea } from '@/components/ui/textarea'
import { fmGet, fmPost, fmtTime } from '@/lib/fm-api'
import { confirmAsk, Empty, ErrorState, go, PageSkeleton } from './app'

/* FM 行为管理：每群回复风格/触发词、敏感词/黑名单、定时消息、存图图库。
   数据直达 fmbot（/api/v2/behavior/*），保存后下一条消息即生效，无需重启。 */

const post = (sub: string, body: any) => fmPost('/api/v2/behavior/' + sub, body)

function Chips({ items, onRemove, busy }: { items: string[]; onRemove: (w: string) => void; busy: boolean }) {
  if (!items.length) return <p className='text-xs text-muted-foreground'>暂无</p>
  return (
    <div className='flex flex-wrap gap-1.5'>
      {items.map((w) => (
        <Badge key={w} variant='secondary' className='gap-1 pr-1'>
          <span className='max-w-[180px] truncate'>{w}</span>
          <button type='button' disabled={busy} aria-label={'删除 ' + w}
            className='rounded px-1 text-muted-foreground hover:text-destructive'
            onClick={() => onRemove(w)}>×</button>
        </Badge>
      ))}
    </div>
  )
}

export function BehaviorPage() {
  const [data, setData] = useState<any>(null)
  const [err, setErr] = useState('')
  const [busy, setBusy] = useState(false)
  const [gid, setGid] = useState('')
  const [style, setStyle] = useState('')
  const [newTrigger, setNewTrigger] = useState('')
  const [newWord, setNewWord] = useState('')
  const [newBlocked, setNewBlocked] = useState('')
  const [blockedNote, setBlockedNote] = useState('')
  const [schedText, setSchedText] = useState('')
  const [schedAt, setSchedAt] = useState('')
  const [schedRepeat, setSchedRepeat] = useState('')
  const [rename, setRename] = useState<Record<string, string>>({})

  const load = useCallback(async (groupId?: string) => {
    try {
      const r = await fmGet('/api/v2/behavior/overview' + (groupId ? '?group_id=' + encodeURIComponent(groupId) : ''))
      setData(r); setErr('')
      if (r.group) { setGid(String(r.group.group_id)); setStyle(r.group.style || '') }
    } catch (e: any) { setErr(e.message) }
  }, [])
  useEffect(() => { load() }, [load])

  const run = async (fn: () => Promise<any>, okMsg: string) => {
    setBusy(true)
    try { await fn(); toast.success(okMsg); await load(gid || undefined) }
    catch (e: any) { toast.error(e.message) } finally { setBusy(false) }
  }

  if (err && !data) return <ErrorState message={err} onRetry={() => load()} />
  if (!data) return <PageSkeleton variant='cards' />
  const group = data.group
  const triggers: string[] = group?.triggers || []

  return (
    <div className='space-y-4'>
      <p className='text-xs text-muted-foreground'>保存后下一条消息即生效，无需重启 FM。敏感词/黑名单命中时 FM 静默忽略（与机器人防护一致），主人不受影响。</p>

      <Card>
        <CardHeader className='pb-2'><CardTitle className='text-base'>每群回复风格与触发词</CardTitle></CardHeader>
        <CardContent className='space-y-3'>
          <select value={gid} disabled={busy} aria-label='选择群'
            className='h-9 w-full min-w-0 rounded-md border bg-transparent px-2 text-sm sm:max-w-sm'
            onChange={(e) => load(e.target.value)}>
            {(data.groups || []).map((g: any) => (
              <option key={g.group_id} value={g.group_id}>
                {(g.name || g.group_id) + '（' + g.group_id + '）' + (g.active ? '' : ' · 未启用')}
              </option>
            ))}
          </select>
          {group ? (<>
            <div className='space-y-1.5'>
              <p className='text-sm font-medium'>触发词 <span className='text-xs font-normal text-muted-foreground'>群友以触发词开头即可唤醒 FM（另有 @FM / fm 前缀），最多 12 个</span></p>
              <Chips items={triggers} busy={busy}
                onRemove={(w) => run(() => post('group', { group_id: gid, triggers: triggers.filter((x) => x !== w) }), '触发词已删除')} />
              <div className='flex gap-2'>
                <Input value={newTrigger} onChange={(e) => setNewTrigger(e.target.value)} placeholder='新触发词（2–32 字）' className='min-w-0' />
                <Button disabled={busy || !newTrigger.trim()} onClick={() => run(async () => {
                  await post('group', { group_id: gid, triggers: [...triggers, newTrigger.trim()] }); setNewTrigger('')
                }, '触发词已添加')}>添加</Button>
              </div>
            </div>
            <div className='space-y-1.5'>
              <p className='text-sm font-medium'>本群回复风格 <span className='text-xs font-normal text-muted-foreground'>{group.has_own_style ? '当前为本群专属' : '当前用默认群风格，填写保存后变为本群专属'}，上限 1200 字</span></p>
              <Textarea value={style} onChange={(e) => setStyle(e.target.value)} rows={4}
                placeholder={group.default_style ? '默认：' + group.default_style : '如：说话简短、爱接梗'} />
              <div className='flex flex-wrap gap-2'>
                <Button disabled={busy || !style.trim()} onClick={() => run(() => post('group', { group_id: gid, style }), '回复风格已保存')}>保存风格</Button>
                <Button variant='outline' disabled={busy || !group.has_own_style}
                  onClick={async () => { if (await confirmAsk('恢复默认风格？', '将清空本群专属回复风格。')) run(() => post('group', { group_id: gid, clear_style: true }), '已恢复默认风格') }}>恢复默认</Button>
              </div>
            </div>
            <label className='flex items-center gap-2 text-sm'>
              <Switch checked={!!group.saved_image_enabled} disabled={busy}
                onCheckedChange={(v) => run(() => post('group', { group_id: gid, saved_image_enabled: v }), v ? '本群存图已开启' : '本群存图已关闭')} />
              本群存图/取图
            </label>
            <label className='flex items-center gap-2 text-sm'>
              <Switch checked={group.auto_collect_enabled !== false} disabled={busy}
                onCheckedChange={(v) => run(() => post('group', { group_id: gid, auto_collect_enabled: v }), v ? '本群自动收集已开启' : '本群自动收集已关闭')} />
              本群自动收集好图
              <span className='text-xs text-muted-foreground'>群图质量达标时静默入库，不发消息；群里发「关闭自动收集」也可关</span>
            </label>
          </>) : <Empty>暂无群</Empty>}
        </CardContent>
      </Card>

      <div className='grid gap-4 lg:grid-cols-2'>
        <Card>
          <CardHeader className='pb-2'><CardTitle className='text-base'>敏感词</CardTitle></CardHeader>
          <CardContent className='space-y-3'>
            <p className='text-xs text-muted-foreground'>消息包含敏感词（忽略空格/大小写）时 FM 不响应、不进模型。</p>
            <Chips items={data.sensitive_words || []} busy={busy}
              onRemove={(w) => run(() => post('sensitive', { action: 'remove', word: w }), '敏感词已删除')} />
            <div className='flex gap-2'>
              <Input value={newWord} onChange={(e) => setNewWord(e.target.value)} placeholder='新敏感词' className='min-w-0' />
              <Button disabled={busy || !newWord.trim()} onClick={() => run(async () => {
                await post('sensitive', { action: 'add', word: newWord.trim() }); setNewWord('')
              }, '敏感词已添加')}>添加</Button>
            </div>
          </CardContent>
        </Card>

        <Card>
          <CardHeader className='pb-2'><CardTitle className='text-base'>黑名单</CardTitle></CardHeader>
          <CardContent className='space-y-3'>
            <p className='text-xs text-muted-foreground'>名单内成员的消息与戳一戳 FM 一律忽略。填 QQ 号（Matrix 填完整 ID）。</p>
            {(data.blocked_users || []).length ? (
              <ul className='space-y-1.5 text-sm'>
                {data.blocked_users.map((u: any) => (
                  <li key={u.user_id} className='flex items-center gap-2'>
                    <span className='min-w-0 flex-1 truncate'>{u.user_id}{u.note ? ' · ' + u.note : ''}</span>
                    <Button variant='outline' size='sm' disabled={busy}
                      onClick={() => run(() => post('blacklist', { action: 'remove', user_id: u.user_id }), '已移出黑名单')}>移除</Button>
                  </li>
                ))}
              </ul>
            ) : <p className='text-xs text-muted-foreground'>暂无</p>}
            <div className='flex flex-wrap gap-2'>
              <Input value={newBlocked} onChange={(e) => setNewBlocked(e.target.value)} placeholder='QQ 号' className='min-w-0 flex-1' />
              <Input value={blockedNote} onChange={(e) => setBlockedNote(e.target.value)} placeholder='备注（可选）' className='min-w-0 flex-1' />
              <Button disabled={busy || !newBlocked.trim()} onClick={() => run(async () => {
                await post('blacklist', { action: 'add', user_id: newBlocked.trim(), note: blockedNote.trim() })
                setNewBlocked(''); setBlockedNote('')
              }, '已加入黑名单')}>添加</Button>
            </div>
          </CardContent>
        </Card>
      </div>

      <Card>
        <CardHeader className='pb-2'><CardTitle className='text-base'>定时消息</CardTitle></CardHeader>
        <CardContent className='space-y-3'>
          <p className='text-xs text-muted-foreground'>到点 FM 把正文原样发到所选群（上方选中的群）。群未启用/离线时会顺延重试。定时消息在此统一新建与取消；系统定时器在<button type='button' className='mx-0.5 underline underline-offset-2' onClick={() => go('security')}>安全与定时</button>页查看。</p>
          <Textarea value={schedText} onChange={(e) => setSchedText(e.target.value)} rows={2} placeholder='要发送的内容' />
          <div className='flex flex-wrap items-center gap-2'>
            <Input type='datetime-local' value={schedAt} onChange={(e) => setSchedAt(e.target.value)} className='w-auto min-w-0' aria-label='发送时间' />
            <select value={schedRepeat} onChange={(e) => setSchedRepeat(e.target.value)} aria-label='重复'
              className='h-9 rounded-md border bg-transparent px-2 text-sm'>
              <option value=''>只发一次</option>
              <option value='daily'>每天</option>
            </select>
            <Button disabled={busy || !schedText.trim() || !schedAt || !gid} onClick={() => run(async () => {
              const due = Math.floor(new Date(schedAt).getTime() / 1000)
              if (!due || due <= Date.now() / 1000) throw new Error('发送时间须在未来')
              await post('schedule', { action: 'create', group_id: gid, text: schedText.trim(), due_at: due, repeat: schedRepeat })
              setSchedText('')
            }, '定时消息已设定')}>设定</Button>
          </div>
          {(data.schedules || []).length ? (
            <ul className='space-y-1.5 text-sm'>
              {data.schedules.map((s: any) => (
                <li key={s.id} className='flex items-center gap-2'>
                  <span className='min-w-0 flex-1 truncate'>
                    {fmtTime(s.due_at)} · 群 {s.group_id}{s.repeat === 'daily' ? ' · 每天' : ''}{s.failed ? ' · 发送失败多次' : ''} · {s.text}
                  </span>
                  <Button variant='outline' size='sm' disabled={busy}
                    onClick={async () => { if (await confirmAsk('取消这条定时消息？', s.text, true)) run(() => post('schedule', { action: 'delete', id: s.id }), '已取消') }}>取消</Button>
                </li>
              ))}
            </ul>
          ) : <p className='text-xs text-muted-foreground'>暂无待发定时消息</p>}
        </CardContent>
      </Card>

      <Card>
        <CardHeader className='pb-2'><CardTitle className='text-base'>存图图库</CardTitle></CardHeader>
        <CardContent className='space-y-4'>
          <p className='text-xs text-muted-foreground'>群友发「关键词.jpg」取图。删图只删登记、归档原图保留；改关键词后旧词不再出图。</p>
          <div className='flex flex-wrap items-center gap-2 rounded-md border p-3'>
            <label className='flex items-center gap-2 text-sm'>
              <Switch checked={data.auto_collect?.global_enabled !== false} disabled={busy}
                onCheckedChange={(v) => run(() => post('saved-images', { action: 'auto_collect', enabled: v }), v ? '自动收集已全局开启' : '自动收集已全局关闭')} />
              自动收集好图（全局）
            </label>
            <span className='text-xs text-muted-foreground'>
              质量达标的群图静默收进「{data.auto_collect?.keyword || '自动收集'}」，截图/表情/小图不收，
              每群每小时最多 {data.auto_collect?.hourly_limit_per_group ?? 6} 张、每天最多 {data.auto_collect?.daily_limit_per_group ?? 20} 张；
              已收 {data.auto_collect?.stats?.total ?? 0} 张，近 24 小时 {data.auto_collect?.stats?.last_24h ?? 0} 张。
              本群存图关闭时自动收集一并暂停。
            </span>
          </div>
          {(data.saved_images || []).length ? data.saved_images.map((g: any) => (
            <div key={g.keyword} className='space-y-2 border-b pb-3 last:border-0'>
              <div className='flex flex-wrap items-center gap-2'>
                <span className='font-medium'>{g.keyword}</span>
                <Badge variant='secondary'>{g.count} 张</Badge>
                <Input value={rename[g.keyword] || ''} placeholder='新关键词' className='h-8 w-28 min-w-0 sm:w-32'
                  onChange={(e) => setRename({ ...rename, [g.keyword]: e.target.value })} />
                <Button variant='outline' size='sm' disabled={busy || !(rename[g.keyword] || '').trim()}
                  onClick={() => run(() => post('saved-images', { action: 'rename_keyword', keyword: g.keyword, new_keyword: rename[g.keyword].trim() }), '关键词已修改')}>改名</Button>
                <Button variant='destructive' size='sm' disabled={busy}
                  onClick={async () => { if (await confirmAsk('删除整个关键词？', `「${g.keyword}」下 ${g.count} 张图将全部取消登记。`, true)) run(() => post('saved-images', { action: 'delete_keyword', keyword: g.keyword, confirm: true }), '已删除') }}>删整词</Button>
              </div>
              <div className='flex flex-wrap gap-2'>
                {g.images.map((img: any) => (
                  <figure key={img.id} className='w-24 space-y-1'>
                    <img src={img.src} alt={g.keyword} loading='lazy' className='h-24 w-24 rounded-md border object-cover' />
                    <figcaption className='space-y-0.5 text-[11px] text-muted-foreground'>
                      <span className='block truncate' title={(img.tags || []).join('、')}>
                        {img.auto ? '自动收集' : '手动存图'}{img.width ? ` · ${img.width}x${img.height}` : ''}
                        {img.room ? ` · ${String(img.room).replace('qq_group_', '群')}` : ''}
                        {img.created_at ? ` · ${fmtTime(img.created_at)}` : ''}
                      </span>
                      {(img.tags || []).length ? <span className='block truncate'>{(img.tags || []).join('、')}</span> : null}
                      <span className='flex items-center justify-between'>
                      <span>#{img.id}</span>
                      <button type='button' disabled={busy} className='text-destructive hover:underline'
                        onClick={async () => { if (await confirmAsk('删除这张图？', `关键词「${g.keyword}」#${img.id}，归档原图保留。`, true)) run(() => post('saved-images', { action: 'delete', id: img.id, confirm: true }), '已删除') }}>删除</button>
                      </span>
                    </figcaption>
                  </figure>
                ))}
              </div>
            </div>
          )) : <Empty>图库为空，群里引用图片发「命名关键词」即可存图</Empty>}
        </CardContent>
      </Card>
    </div>
  )
}
