"""Platform-neutral chat management with explicit adapter callbacks."""
from __future__ import annotations

import asyncio
import re
from urllib.parse import urlencode

from .tools import _http_json

_RECALL = {
    "撤回": False, "撤回刚才": False, "撤回最近": False, "撤回最近消息": False,
    "撤回全部": True, "撤回所有": True, "撤回最近所有消息": True, "撤回最近全部消息": True,
    "撤回全部消息": True, "撤回所有消息": True,
}
_REPEAT = {
    "复读开": True, "复读开启": True, "开启复读": True, "打开复读": True, "跟风复读开": True,
    "复读关": False, "复读关闭": False, "关闭复读": False, "关掉复读": False, "跟风复读关": False,
}


def chat_command(text: str) -> tuple[str, str] | None:
    compact = re.sub(r"\s+", "", text).casefold()
    if compact in ("fm上线", "fm下线"):
        return "online", "1" if compact == "fm上线" else "0"
    compact = re.sub(r"^@?fm[,，:：]?", "", compact)
    if compact in _RECALL:
        return "recall", "all" if _RECALL[compact] else ""
    if compact in _REPEAT:
        return "repeat", "1" if _REPEAT[compact] else "0"
    if compact in ("复读状态", "跟风复读状态"):
        return "repeat", ""
    return None


def is_bang_command(text: str) -> bool:
    return bool(re.match(r"^(?:@?fm(?:bot)?[\s,:，：]*)?![a-z]", text.strip(), re.IGNORECASE))


def room_online(store, room: str) -> bool:
    return store.get_kv(f"online:{room}", "1") != "0"


def repeat_text(cfg, store, room, group, sender, text) -> str:
    if store.get_kv(f"repeat:{room}") != "1":
        return ""
    if not text or len(text) > 40 or "\n" in text or text.lstrip().startswith(("[", "!", "/", "。")):
        return ""
    try:
        result = _http_json(cfg.domain_url.rstrip("/") + "/repeat-follow/check",
                            {"group_id": group, "sender_id": sender, "text": text}, timeout_s=2)
    except (OSError, ValueError):
        return ""
    return str(result.get("text") or "") if result.get("repeat") else ""


async def dispatch_chat_command(command, *, store, cfg, room, chat, is_owner, group, send, recall):
    action, arg = command
    if not is_owner:
        await send("此指令仅主人可用。")
        return
    if action in ("online", "repeat") and not group:
        message = "此指令仅适用于群或房间。"
    elif action == "online":
        store.set_kv(f"online:{room}", arg)
        message = "FM 已上线。" if arg == "1" else "FM 已下线，可用 FM上线 恢复。"
    elif action == "repeat":
        url = cfg.domain_url.rstrip("/") + "/repeat-follow/state"
        payload = {"group_id": chat, "enabled": arg == "1"}
        try:
            state = await asyncio.to_thread(_http_json, url if arg else url + "?" + urlencode({"group_id": chat}),
                                            payload if arg else None, timeout_s=4)
        except (OSError, ValueError):
            message = "复读设置服务暂不可用。"
        else:
            enabled = bool(state.get("enabled"))
            if arg:
                store.set_kv(f"repeat:{room}", "1" if enabled else "0")
            message = "跟风复读已开启。" if enabled else "跟风复读已关闭。"
    elif action == "recall":
        ids = store.recent_sent(room, arg == "all")
        if not ids:
            message = "最近两分钟内没有可撤回的消息。"
        else:
            count = 0
            for message_id in ids:
                if await recall(message_id):
                    store.forget_sent(room, message_id)
                    count += 1
            message = f"已撤回 {count} 条消息，{len(ids) - count} 条失败。"
    else:
        return
    await send(message)
