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


def progress_request(text: str) -> bool:
    return text.strip().rstrip("。？！!?") in ("/status", "任务进度")


def progress_line(run: dict) -> str:
    return f"已运行 {run['elapsed']} 秒，当前在{run['phase']}，完成了 {run['completed_tools']} 次工具调用。"


def task_progress(store, room: str, sender: str, owner: bool) -> str:
    runs = store.agent_progress(room, sender=None if owner else sender)
    return "\n".join(progress_line(run) for run in runs[:5]) if runs else "当前没有正在处理的任务。"


def task_halt(text: str) -> str:
    compact = re.sub(r"\s+", "", text).casefold().rstrip("。！!")
    if compact in ("停止当前任务", "停止agent", "停止任务", "停掉当前任务"):
        return "current"
    return "all" if compact == "全部停止" else ""


def halt_task(store, room: str, sender: str, owner: bool, mode: str, reply: str = "") -> str:
    if mode == "all" and not owner:
        return "只有主人可以停止当前会话中的全部任务。"
    stopped = store.stop_agents(room, sender="" if owner and (mode == "all" or reply) else sender,
                                message_id=reply if mode != "all" else "")
    return f"已停止 {stopped} 个任务。" if stopped else "当前没有可停止的任务。"


def registered_trigger(store, room: str, text: str) -> str | None:
    for prefix in sorted(store.chat_triggers(room), key=len, reverse=True):
        match = re.match(re.escape(prefix) + (r"(?![A-Za-z0-9_])" if prefix[-1].isascii() and prefix[-1].isalnum() else ""),
                         text, re.IGNORECASE)
        if match:
            return text[match.end():].lstrip(" ,，:：\t")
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
        target = cfg.matrix_qq_bridges.get(chat, "") if room.startswith("mx_room_") else chat
        if target:
            try:
                await asyncio.to_thread(_http_json, cfg.domain_url.rstrip("/") + "/group-state",
                                        {"group_id": target, "online": arg == "1"}, timeout_s=3)
            except (OSError, ValueError, KeyError):
                pass
        message = "FM 已上线。" if arg == "1" else "FM 已下线，可用 FM上线 恢复。"
    elif action == "repeat":
        url = cfg.domain_url.rstrip("/") + "/repeat-follow/state"
        chat = cfg.matrix_qq_bridges.get(chat, chat)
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
        if store.get_kv(f"capability:{room}:recall", "1") == "0":
            await send("当前会话未启用撤回功能。")
            return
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
