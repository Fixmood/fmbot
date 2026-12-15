"""Platform-neutral chat management with explicit adapter callbacks."""
from __future__ import annotations

import asyncio
import re
import time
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
    compact = compact.rstrip("。！!")
    # 主人自然语言：「fm 关闭这个群的复读」「把本群复读关了」等规则直达，不走模型。
    m = re.fullmatch(r"(?:请|帮我|麻烦)?(关闭|关掉|开启|打开)(?:这个群|本群|该群|群里|群)?(?:的)?(?:跟风)?复读(?:功能)?", compact)
    if m:
        return "repeat", "0" if m.group(1) in ("关闭", "关掉") else "1"
    m = re.fullmatch(r"(?:请|帮我|麻烦)?(?:把)?(?:这个群|本群|该群|群里|群)?(?:的)?(?:跟风)?复读(?:功能)?(关掉|关闭|关了|关|开启|打开|开了|开)", compact)
    if m:
        return "repeat", "0" if m.group(1).startswith("关") else "1"
    if compact in ("复读状态", "跟风复读状态") or re.fullmatch(r"(?:这个群|本群|该群)?(?:的)?(?:跟风)?复读(?:开着吗|开了吗|状态)", compact):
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


async def dispatch_chat_command(command, *, store, cfg, room, chat, is_owner, group, send, recall, sender=""):
    action, arg = command
    # 「撤回」(single, latest only) is open to everyone; 撤回全部/online/repeat stay owner-only.
    if not is_owner and not (action == "recall" and arg != "all"):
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
        # Non-owners may only recall FM replies from their own conversation
        # thread; the owner is unrestricted. No rate limit.
        ids = store.recent_sent(room, arg == "all", sender="" if is_owner else str(sender or ""))
        if not ids:
            message = ("最近两分钟内没有可撤回的消息。" if is_owner
                       else "最近两分钟内没有你对话里可撤回的消息。")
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


# --- 存图/取图（彼方格式，纯规则不走模型） ---
# 存图：引用图片或同消息带图发「命名<关键词>」/「命名 <关键词>」，或先发图后命名。
# 取图：「<关键词>.jpg」回一张，「<关键词>.jpg*N」逐张回 N 张（上限 10）。
SAVED_IMAGE_MAX_KEYWORD = 30
SAVED_IMAGE_MAX_FETCH = 10
_SAVED_KEYWORD_BAD = re.compile(r"[\s\[\]*/\\]|[\x00-\x1f\x7f]")


def valid_saved_keyword(keyword: str) -> bool:
    keyword = (keyword or "").strip()
    return bool(
        keyword
        and len(keyword) <= SAVED_IMAGE_MAX_KEYWORD
        and ".jpg" not in keyword.casefold()
        and not _SAVED_KEYWORD_BAD.search(keyword)
    )


def saved_image_command(text: str) -> tuple[str, str, int] | None:
    """Parse a 存图/取图 command from the full message text.

    Returns ("save", keyword, 1), ("fetch", keyword, count),
    ("invalid", "", 0) for a malformed 命名 attempt, or None when the
    message is not this command at all (normal chat flow continues).
    Only an exact full-message match triggers; bare keywords never do.
    """
    s = (text or "").strip()
    if not s:
        return None
    if s.startswith("命名"):
        keyword = s[len("命名"):].strip()
        if valid_saved_keyword(keyword):
            return "save", keyword, 1
        return "invalid", "", 0
    match = re.fullmatch(r"([^\s\[\]*/\\]+)\.jpg(?:\*(\d{1,3}))?", s, re.IGNORECASE)
    if match and valid_saved_keyword(match.group(1)):
        count = int(match.group(2)) if match.group(2) else 1
        return "fetch", match.group(1), max(1, count)
    return None


# --- 存图开关（按群，群友可控；彼方在线时关掉避免抢指令） ---
# 格式沿用复读开关约定：「开启存图/存图开」开，「关闭存图/存图关」关，「存图状态」查询。
_SAVED_IMAGE_SWITCH = {
    "存图开": True, "存图开启": True, "开启存图": True, "打开存图": True,
    "存图关": False, "存图关闭": False, "关闭存图": False, "关掉存图": False,
}


def saved_image_switch_command(text: str):
    """Parse a 存图开关 command; returns True/False/"status"/None.

    Exact full-message match only (optional @fm prefix, spaces ignored),
    so normal chat mentioning 存图 never toggles anything.
    """
    compact = re.sub(r"\s+", "", text or "").casefold()
    compact = re.sub(r"^@?fm[,，:：]?", "", compact)
    if compact in _SAVED_IMAGE_SWITCH:
        return _SAVED_IMAGE_SWITCH[compact]
    if compact == "存图状态":
        return "status"
    return None


def saved_image_enabled(store, room: str) -> bool:
    """Per-group 存图 switch, default on; persisted in kv_state."""
    return store.get_kv(f"saved_image:{room}", "1") != "0"
