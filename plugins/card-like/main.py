"""名片点赞插件（纯规则不走模型）。

群里发「赞我/求赞/帮我点个赞」给自己点满，「赞 @某人」给对方点满，
@机器人 发「赞」给自己点；私聊发求赞短语给自己点。
好友每天上限 10、非好友 50，由核心 event.send_like 判定并批量点满
（剩余配额不足一批时核心自动逐个点）。已点满/点不上都会回复，
同一发送者对同一对象 10 分钟内只提示一次（明确 @机器人/主人本人不限频），
已点满名单按天存 ctx.kv，重启不丢。

@别人没 @机器人时不抢：消息以 @别人 开头喊「赞我」是喊别人点，静默；
「赞 @某人」顺序相反，正常处理。
"""
from __future__ import annotations

import json
import re
import time

try:  # FM 核心里运行
    from fmbot.plugin_api import RouteResult
except ImportError:  # 独立分发时不依赖核心包
    class RouteResult:  # noqa: D101
        def __init__(self, action="pass", payload=None):
            self.action = action
            self.payload = payload

_ID_RE = re.compile(r"[1-9][0-9]*")
_LIKE_PHRASE_RE = re.compile(
    r"^(?:请|麻烦|帮忙|帮我|给我|给我也|能|可以)?(?:点个?|回个?|互|刷)?(?:名片)?赞(?:我|一下|一个|一哈|好吗)?(?:啊|呀|吧|呢|啦|嘛|哦|谢谢|感谢|plz|[!！~～?？。])*$",
    re.IGNORECASE,
)
_EXACT = ("赞我", "赞赞我", "求赞", "互赞", "回赞", "名片赞", "点赞",
          "点个赞", "给我点赞", "帮我点赞", "帮我赞", "赞一下")


def is_pure_like_request(text: str, bot_name: str = "fm") -> bool:
    """识别独立成句的求赞短语，如「赞我」「帮我点个赞」，不误触正常聊天。"""
    s = re.sub(r"\[CQ:[^\]]+\]", "", text or "")
    if bot_name:
        s = re.sub(rf"^(?:@?(?:{re.escape(bot_name)}(?:bot)?))[,，:：\s]*", "",
                   s.strip(), flags=re.IGNORECASE)
    s = re.sub(r"\s+", "", s)
    if not s or len(s) > 16:
        return False
    if s in _EXACT:
        return True
    return len(s) >= 2 and s != "赞啊" and s != "赞哦" and bool(_LIKE_PHRASE_RE.fullmatch(s))


class CardLikePlugin:
    def __init__(self, ctx):
        self.ctx = ctx
        cfg = ctx.config or {}
        self.bot_name = str(cfg.get("bot_name", "fm"))
        self.owner_label = str(cfg.get("owner_label", "主人"))
        self.notice_cooldown = float(cfg.get("notice_cooldown_seconds", 600))
        self._daily_liked: dict[str, set[str]] = {}
        self._liking: set[str] = set()
        self._notice_at: dict[tuple[str, str, str], float] = {}
        self._zero_at: dict[tuple[str, str, str], float] = {}

    def _log_skip(self, event, target, reason, detail=""):
        gid = event.room.removeprefix("qq_group_") if event.is_group else ""
        line = (f"card_like group={gid or '-'} sender={event.sender or '-'} "
                f"target={target or '-'} reason={reason}")
        if detail:
            line += f" detail={detail[:200]}"
        self.ctx.log(line)

    def _cleaned(self, text: str) -> str:
        s = (text or "").strip()
        if self.bot_name and re.match(
                rf"^(?:@?(?:{re.escape(self.bot_name)}(?:bot)?))(?:$|[\s,:，：?!？！~～]|[^\x00-\x7f])",
                s, flags=re.IGNORECASE):
            s = re.sub(rf"^(?:@?(?:{re.escape(self.bot_name)}(?:bot)?))[,，:：\s]*", "",
                       s, count=1, flags=re.IGNORECASE).strip()
        return s

    def route(self, event, stage="late"):
        if stage != "late":
            return RouteResult("pass")
        pure = is_pure_like_request(event.text, self.bot_name)
        if not event.is_group:
            if pure:
                return RouteResult("handled", {"target": event.sender, "explicit": True})
            return RouteResult("pass")
        bare = self._cleaned(event.text) == "赞"
        targets = list(getattr(event, "mentions", []) or [])
        addressed = bool(getattr(event, "addressed", False) or event.mentioned_bot)
        if targets and not addressed and getattr(event, "mention_leading", False) and (bare or pure):
            # "@别人 赞我/求赞" 是喊别人点赞，静默；"赞 @某人" 保持原行为。
            return RouteResult("ignore")
        if not (bare or pure):
            return RouteResult("pass")
        if len(targets) > 1:
            self._log_skip(event, ",".join(q for q in targets if _ID_RE.fullmatch(q)),
                           "multiple_targets")
            return RouteResult("ignore")
        if targets and not _ID_RE.fullmatch(targets[0]):
            self._log_skip(event, "", "invalid_target")
            return RouteResult("ignore")
        if targets or addressed or not bare:
            return RouteResult("handled", {
                "target": targets[0] if targets else event.sender,
                "explicit": addressed,
            })
        self._log_skip(event, "", "missing_target")
        return RouteResult("ignore")

    async def _label(self, event, target, known_name):
        if known_name:
            return known_name
        if getattr(event, "resolve_name", None) is not None:
            name = await event.resolve_name(target)
            if name:
                return name
        return f"QQ {target}"

    async def execute(self, event, payload):
        target = str(payload.get("target") or "")
        uid = event.sender
        if not target or not uid:
            return
        tm = time.gmtime(time.time() + 8 * 3600)
        today_k = f"{tm.tm_year:04d}-{tm.tm_mon:02d}-{tm.tm_mday:02d}"
        # 当日已点满名单落盘：重启后不再靠接口返回 0 才知道，
        # 也避免把「已点过」误判成无响应而沉默。
        if today_k not in self._daily_liked:
            try:
                persisted = json.loads(self.ctx.kv.get(f"card_like_daily:{today_k}") or "[]")
            except Exception:
                persisted = []
            self._daily_liked[today_k] = {str(q) for q in persisted if str(q).isdigit()}
        seen = self._daily_liked[today_k]
        for old_k in [k for k in list(self._daily_liked) if k != today_k]:
            self._daily_liked.pop(old_k, None)
        explicit = bool(payload.get("explicit"))
        owner_self = event.is_owner and target == uid
        known_name = (self.owner_label if owner_self else event.sender_name) if target == uid else ""
        now_s = time.time()
        # 限频按发送者区分：A 问过已点满，不能吞掉 B 的询问。
        notice_key = (event.room, uid, target)

        def notice_allowed() -> bool:
            # 已点满/失败也要回一句，但同一发送者对同一对象冷却期内
            # 只回一次，防连发刷屏；明确 @机器人 或主人本人不受限频。
            if explicit or owner_self:
                self._notice_at[notice_key] = now_s
                return True
            if now_s - self._notice_at.get(notice_key, 0.0) < self.notice_cooldown:
                return False
            self._notice_at[notice_key] = now_s
            return True

        async def reply_already_full() -> None:
            if target == uid:
                msg = "今天已经给你点满啦，明天再来～"
            else:
                who = await self._label(event, target, known_name)
                msg = f"今天已经帮 {who} 点满啦，明天再来～"
            await event.send_text(msg)

        if target in seen:
            self._log_skip(event, target, "already_liked_today")
            if notice_allowed():
                await reply_already_full()
            return
        if target in self._liking:
            self._log_skip(event, target, "request_in_progress")
            return
        if (not explicit and not owner_self
                and now_s - self._zero_at.get(notice_key, 0.0) < self.notice_cooldown):
            self._log_skip(event, target, "zero_cooldown")
            return
        self._liking.add(target)
        try:
            if getattr(event, "send_like", None) is None:
                res = {"liked": 0, "note": "点赞接口无响应"}
            else:
                res = await event.send_like(target) or {}
        finally:
            self._liking.discard(target)
        liked_n = int(res.get("liked") or 0)
        note = str(res.get("note") or "")
        at_limit = any(k in note for k in ("上限", "已点", "点满", "超过", "过"))
        if liked_n == 0:
            self._log_skip(event, target, "qq_like_max_returned_zero", detail=note)
            self._zero_at[notice_key] = now_s
            if not note:
                note = "点赞接口无响应"
        if liked_n > 0 or at_limit:
            seen.add(target)
            try:
                self.ctx.kv.set(f"card_like_daily:{today_k}", json.dumps(sorted(seen)))
            except Exception:
                pass
        if liked_n > 0:
            # 成功回复不占用已点满/失败提示的限频窗口。
            who = await self._label(event, target, known_name)
            msg = (f"已经帮 {who} 把今天的 {liked_n} 个名片赞全点满啦～"
                   if owner_self
                   else f"好哒，已帮 {who} 把今天的 {liked_n} 个名片赞点满啦～")
            await event.send_text(msg)
        elif at_limit:
            if notice_allowed():
                await reply_already_full()
        elif notice_allowed():
            if explicit or owner_self:
                who = await self._label(event, target, known_name)
                msg = f"给 {who} 点名片赞失败了：{note}"
            elif target == uid:
                msg = "这次没点上，可能是今天已经给你点满了，或你没开陌生人点赞，明天再试试～"
            else:
                who = await self._label(event, target, known_name)
                msg = f"给 {who} 这次没点上，可能是今天已经点满了，或对方没开陌生人点赞，明天再试试～"
            await event.send_text(msg)


def setup(ctx):
    return CardLikePlugin(ctx)
