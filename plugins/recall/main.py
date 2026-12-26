"""撤回插件（纯规则不走模型）。

「撤回/撤回刚才/撤回最近」开放给所有人、无限频：每人只能撤机器人
回复自己对话的那条，撤不到别人的；主人不受限。
「撤回全部/撤回所有」仅主人可用，撤近期全部。
@别人没 @机器人时不抢指令。

核心需注入 event.list_sent(all, sender) / event.recall_message(id) /
event.forget_sent(id)；能力开关存 ctx.kv 的 capability:<room>:recall
（与 FM 本体原键名一致），关了回复「当前会话未启用撤回功能。」
"""
from __future__ import annotations

import re

try:
    from fmbot.plugin_api import RouteResult
except ImportError:
    class RouteResult:  # noqa: D101
        def __init__(self, action="pass", payload=None):
            self.action = action
            self.payload = payload

_RECALL = {
    "撤回": False, "撤回刚才": False, "撤回最近": False, "撤回最近消息": False,
    "撤回全部": True, "撤回所有": True, "撤回最近所有消息": True, "撤回最近全部消息": True,
    "撤回全部消息": True, "撤回所有消息": True,
}


def parse_recall(text: str, bot_name: str = "fm"):
    """返回 True 撤全部 / False 撤一条 / None 不是撤回指令。"""
    compact = re.sub(r"\s+", "", text or "").casefold()
    if bot_name:
        compact = re.sub(rf"^@?{re.escape(bot_name)}[,，:：]?", "", compact)
    return _RECALL.get(compact)


class RecallPlugin:
    def __init__(self, ctx):
        self.ctx = ctx
        self.bot_name = str((ctx.config or {}).get("bot_name", "fm"))

    def route(self, event, stage="late"):
        if stage != "early" or event.at_others_only:
            return RouteResult("pass")
        arg = parse_recall(event.text, self.bot_name)
        if arg is None:
            return RouteResult("pass")
        return RouteResult("handled", {"all": arg})

    async def execute(self, event, payload):
        all_ = bool(payload.get("all"))
        if all_ and not event.is_owner:
            await event.send_text("此指令仅主人可用。")
            return True
        if self.ctx.kv.get(f"capability:{event.room}:recall", "1") == "0":
            await event.send_text("当前会话未启用撤回功能。")
            return True
        if event.list_sent is None or event.recall_message is None:
            await event.send_text("撤回服务暂不可用。")
            return True
        ids = event.list_sent(all_, "" if event.is_owner else str(event.sender or ""))
        if not ids:
            await event.send_text(
                "最近两分钟内没有可撤回的消息。" if event.is_owner
                else "最近两分钟内没有你对话里可撤回的消息。")
            return True
        count = 0
        for message_id in ids:
            if await event.recall_message(message_id):
                if event.forget_sent is not None:
                    event.forget_sent(message_id)
                count += 1
        await event.send_text(f"已撤回 {count} 条消息，{len(ids) - count} 条失败。")
        return True


def setup(ctx):
    return RecallPlugin(ctx)
