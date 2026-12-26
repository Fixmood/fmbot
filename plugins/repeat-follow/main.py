"""跟风复读插件（纯规则不走模型）。

群里连续相同消息第 N 条（默认第 5 条）时复读一次，第 N+1 条起不跟，
中间插不同消息断链重数。主人可自然说法开关本群复读：
「fm 关闭这个群的复读」「把本群复读关了」「复读状态」等规则直达。

核心以 stage="observe" 把普通群消息交给插件观察；execute 返回
True 表示已复读、False 表示没到条数，核心继续原有逻辑。
宿主可注入 services["repeat_check"](room, group, sender, text)->str
与 services["repeat_state"](room, group, enabled|None)->bool 复用
既有判定/状态服务；没注入时插件用内存链计数 + ctx.kv 开关，下载即用。
开关状态存 ctx.kv 的 repeat:<room>，与 FM 本体原键名一致，数据无损。
@别人没 @机器人时不抢指令。
"""
from __future__ import annotations

import asyncio
import re

try:
    from fmbot.plugin_api import RouteResult
except ImportError:
    class RouteResult:  # noqa: D101
        def __init__(self, action="pass", payload=None):
            self.action = action
            self.payload = payload

_SWITCH = {
    "复读开": True, "复读开启": True, "开启复读": True, "打开复读": True, "跟风复读开": True,
    "复读关": False, "复读关闭": False, "关闭复读": False, "关掉复读": False, "跟风复读关": False,
}


def parse_switch(text: str, bot_name: str = "fm"):
    """返回 True 开 / False 关 / "" 查状态 / None 不是开关指令。"""
    compact = re.sub(r"\s+", "", text or "").casefold()
    if bot_name:
        compact = re.sub(rf"^@?{re.escape(bot_name)}[,，:：]?", "", compact)
    if compact in _SWITCH:
        return _SWITCH[compact]
    compact = compact.rstrip("。！!")
    m = re.fullmatch(r"(?:请|帮我|麻烦)?(关闭|关掉|开启|打开)(?:这个群|本群|该群|群里|群)?(?:的)?(?:跟风)?复读(?:功能)?", compact)
    if m:
        return m.group(1) not in ("关闭", "关掉")
    m = re.fullmatch(r"(?:请|帮我|麻烦)?(?:把)?(?:这个群|本群|该群|群里|群)?(?:的)?(?:跟风)?复读(?:功能)?(关掉|关闭|关了|关|开启|打开|开了|开)", compact)
    if m:
        return not m.group(1).startswith("关")
    if compact in ("复读状态", "跟风复读状态") or re.fullmatch(
            r"(?:这个群|本群|该群)?(?:的)?(?:跟风)?复读(?:开着吗|开了吗|状态)", compact):
        return ""
    return None


def valid_candidate(text: str, max_len: int = 40) -> bool:
    return bool(text) and len(text) <= max_len and "\n" not in text \
        and not text.lstrip().startswith(("[", "!", "/", "。"))


class RepeatFollowPlugin:
    def __init__(self, ctx):
        self.ctx = ctx
        cfg = ctx.config or {}
        self.bot_name = str(cfg.get("bot_name", "fm"))
        self.threshold = int(cfg.get("threshold", 5))
        self.max_len = int(cfg.get("max_len", 40))
        self._chain: dict[str, tuple[str, int]] = {}

    def _enabled(self, room: str) -> bool:
        return self.ctx.kv.get(f"repeat:{room}") == "1"

    def route(self, event, stage="late"):
        if event.at_others_only:
            return RouteResult("pass")
        if stage == "early":
            arg = parse_switch(event.text, self.bot_name)
            if arg is None:
                return RouteResult("pass")
            return RouteResult("handled", {"kind": "switch", "arg": arg})
        if stage == "observe":
            if not event.is_group or not self._enabled(event.room) \
                    or not valid_candidate(event.text, self.max_len):
                return RouteResult("pass")
            return RouteResult("handled", {"kind": "observe"})
        return RouteResult("pass")

    async def execute(self, event, payload):
        if payload.get("kind") == "switch":
            return await self._switch(event, payload.get("arg"))
        return await self._observe(event)

    async def _switch(self, event, arg) -> bool:
        if not event.is_owner:
            await event.send_text("此指令仅主人可用。")
            return True
        if not event.is_group:
            await event.send_text("此指令仅适用于群或房间。")
            return True
        group = event.room.split("_", 2)[-1] if event.room.startswith("qq_group_") else event.room
        service = (getattr(self.ctx, "services", None) or {}).get("repeat_state")
        try:
            if service is not None:
                enabled = await asyncio.to_thread(service, event.room, group, arg)
            elif arg == "":
                enabled = self._enabled(event.room)
            else:
                enabled = bool(arg)
        except Exception:
            await event.send_text("复读设置服务暂不可用。")
            return True
        if arg != "":
            self.ctx.kv.set(f"repeat:{event.room}", "1" if enabled else "0")
        await event.send_text("跟风复读已开启。" if enabled else "跟风复读已关闭。")
        return True

    async def _observe(self, event) -> bool:
        group = event.room.split("_", 2)[-1] if event.room.startswith("qq_group_") else event.room
        service = (getattr(self.ctx, "services", None) or {}).get("repeat_check")
        if service is not None:
            try:
                repeated = await asyncio.to_thread(
                    service, event.room, group, event.sender, event.text)
            except Exception:
                repeated = ""
        else:
            last, count = self._chain.get(event.room, ("", 0))
            count = count + 1 if last == event.text else 1
            self._chain[event.room] = (event.text, count)
            repeated = event.text if count == self.threshold else ""
        if repeated:
            await event.send_text(repeated)
            return True
        return False


def setup(ctx):
    return RepeatFollowPlugin(ctx)
