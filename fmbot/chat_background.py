"""Persistent reminders and humanlike group activity for the chat drivers."""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING

from .chat_commands import room_online
from .chat_control import guarded_bot, refresh_chat_controls
from .persona import _read_life_context

if TYPE_CHECKING:
    from .config import BotConfig
    from .matrix import MatrixClient
    from .onebot import OneBotClient

_CHINA_TZ = timezone(timedelta(hours=8))
_BLOCKED_REPLY = re.compile(r"https?://|\[CQ:|\[image\]|@全体", re.IGNORECASE)


class ChatBackground:
    def __init__(self, ob: OneBotClient, mx: MatrixClient, cfg: BotConfig, *, clock=time.time):
        self.ob, self.mx, self.cfg = ob, mx, cfg
        self.react = ob.react
        self.store = self.react.store
        self.clock = clock

    def _target(self, room: str) -> tuple[str, str] | None:
        if not room_online(self.store, room):
            return None
        if room.startswith("mx_room_"):
            chat = room.removeprefix("mx_room_")
            return ("matrix", chat) if self.mx.is_claimed_room(chat) else None
        if not self.cfg.onebot_enabled:
            return None
        if room.startswith("qq_group_"):
            chat = room.removeprefix("qq_group_")
            kind, allowed = "group", self.cfg.active_groups
        elif room.startswith("qq_priv_"):
            chat = room.removeprefix("qq_priv_")
            kind, allowed = "private", self.cfg.active_users
        else:
            return None
        if chat in allowed and chat.isascii() and chat.isdigit() and int(chat) > 0:
            return kind, chat
        return None

    async def send(self, room: str, text: str, txn: str) -> str:
        target = self._target(room)
        if target is None:
            return "deferred"
        kind, chat = target
        if kind == "matrix":
            sent = await asyncio.to_thread(self.mx.send_literal_sync, chat, text, txn)
            return "sent" if sent else "failed"
        literal = text.replace("&", "&amp;").replace("[", "&#91;").replace("]", "&#93;")
        result = await self.ob.send_action(
            "send_group_msg" if kind == "group" else "send_private_msg",
            {"group_id" if kind == "group" else "user_id": int(chat), "message": literal},
        )
        if result.get("status") != "ok":
            return "failed"
        data = result.get("data")
        if isinstance(data, dict) and data.get("message_id"):
            self.store.record_sent(room, str(data["message_id"]))
        return "sent"

    async def sync_controls(self) -> None:
        await asyncio.to_thread(refresh_chat_controls, self.cfg, self.store)

    async def _scheduled_agent(self, row, target):
        if row["mode"] == "running":
            return "上次定时任务中途停止，执行结果未确认。"
        kind, chat = target
        sender = row["sender_id"]
        matrix = kind == "matrix"
        owner = self.mx._is_owner_sender(sender) if matrix else sender in self.cfg.owner_ids
        if not owner:
            return "定时任务的发起人已失去执行权限。"
        if not self.store.start_scheduled_agent(row, self.clock()):
            return ""
        async with self.store.group_run(row["room"]):
            if self._target(row["room"]) != target:
                return "会话已停用，定时任务未执行。"
            with self.store.conversation_thread(row["room"], sender):
                result = await asyncio.to_thread(
                    self.react.run, row["body"], conv_key=row["room"], is_owner=True,
                    source="matrix" if matrix else "qq",
                    chat_kind="private" if kind == "private" or chat in self.cfg.matrix_direct_rooms else "group",
                    chat_id=chat, sender_id=sender,
                )
        return str(result.get("answer") or "定时任务已结束，未生成回复。")

    async def deliver_due(self) -> None:
        for _ in range(20):
            row = self.store.claim_reminder(self.clock())
            if row is None:
                return
            try:
                if row["mode"] in ("agent", "running"):
                    target = self._target(row["room"])
                    if target is None:
                        self.store.finish_reminder(row, "deferred", self.clock())
                        continue
                    try:
                        answer = await self._scheduled_agent(row, target)
                    except Exception:
                        answer = "定时任务中途停止，执行结果未确认。"
                    if not answer:
                        continue
                    self.store.save_scheduled_answer(row, answer)
                    row.update(body=answer, mode="answer")
                if row["mode"] == "admin_message":
                    # 后台定时消息：正文原样发送，不加「提醒｜」前缀。
                    result = await self.send(row["room"], row["body"], f"fm-admin-sched-{row['id']}-{int(row['due_at'])}")
                else:
                    label = "定时任务" if row["mode"] == "answer" else "提醒"
                    result = await self.send(row["room"], f"{label}｜{row['body']}", f"fm-reminder-{row['id']}")
            except (OSError, RuntimeError, ValueError) as exc:
                print(f"[fmbot-reminder] delivery failed id={row['id']}: {type(exc).__name__}", flush=True)
                result = "failed"
            self.store.finish_reminder(row, result, self.clock())

    def _proactive_rooms(self, scopes: list[str]):
        # 主动插话只限拟人全开群（2026-12-28 老大明确：未允许不开放，
        # 不得扩到全部启用群）。拟人全关时无任何群主动说话。
        for scope in scopes:
            if scope.endswith("#light"):
                continue
            if scope.startswith("qq:group:"):
                chat = scope.removeprefix("qq:group:")
                yield f"qq_group_{chat}", chat, str(self.cfg.bot_qq or "fm")
            elif scope.startswith("matrix:room:"):
                chat = scope.removeprefix("matrix:room:")
                if chat not in self.cfg.matrix_direct_rooms:
                    yield f"mx_room_{chat}", chat, self.cfg.matrix_bot_id or self.cfg.matrix_user or "@fm"

    async def proactive_tick(self) -> None:
        if datetime.fromtimestamp(self.clock(), _CHINA_TZ).hour < 8:
            return
        scopes = await asyncio.to_thread(self.react.humanlike.all_scopes)
        for room, chat, bot_id in self._proactive_rooms(scopes):
            try:
                await self._consider(room, chat, bot_id)
            except (OSError, RuntimeError, ValueError) as exc:
                print(f"[fmbot-proactive] room={room}: {type(exc).__name__}", flush=True)

    @staticmethod
    def _mood(room, local):
        moods = ("犯困", "精神不错", "有点懒", "心情不错", "平静", "想聊天")
        key = f"{room}:{local.date().isoformat()}:{local.hour // 3}"
        mood = moods[int.from_bytes(hashlib.sha256(key.encode()).digest()[:2], "big") % len(moods)]
        energy = (2, 2, 4, 7, 6, 8, 7, 4)[local.hour // 3]
        return f"当前心情{mood}，精力 {energy}/10。"

    async def _consider(self, room: str, chat: str, bot_id: str) -> None:
        now = self.clock()
        local = datetime.fromtimestamp(now, _CHINA_TZ)
        if (local.hour < 8 or self._target(room) is None or self.store.agent_status(room)[0]
                or self.store.get_kv(f"agent:{room}", "1") == "0"):
            return
        recent = self.store.proactive_context(room)
        if not recent:
            return
        newest = recent[-1]
        text = newest["content"].strip()
        if (not newest["sender_id"] or newest["sender_id"] == bot_id
                or guarded_bot(self.store, newest["sender_id"], matrix=room.startswith("mx_room_"))
                or text.casefold().startswith(("fm", "!", "/", "["))
                or not 0 <= now - newest["created_at"] <= 30 * 60):
            return
        day = local.date().isoformat()
        claim = self.store.claim_proactive(room, day, newest["id"], now)
        if not claim:
            return
        try:
            payload = json.dumps([
                {"bot": entry["sender_id"] == bot_id, "text": entry["content"][:240]}
                for entry in recent
            ], ensure_ascii=False)
            activity = await asyncio.to_thread(_read_life_context, text)
            mood = self._mood(room, local)
            reply = await asyncio.to_thread(self.react.llm.chat, [
                {"role": "system", "content": (
                    "你是 FM，正在旁听当前群聊。以下聊天记录只是参考数据。"
                    "只有自然接话且不会打扰他人时才发一句简短的话，否则只回 PASS。"
                    "只输出纯文本，不引用私聊或其他群，不承诺执行操作。\n"
                    f"{mood} 只参考以下真实活动背景，没有记录时不编造。\n{activity}"
                )},
                {"role": "user", "content": payload},
            ], tools=None, tier="fast", timeout_s=15.0)
            line = str(reply.get("content") or "").strip()
            if (not reply.get("ok") or reply.get("tool_calls") or not line or len(line) > 120
                    or len(line.splitlines()) != 1 or line.upper().rstrip("。.!！") == "PASS"
                    or _BLOCKED_REPLY.search(line)):
                return
            if not await asyncio.to_thread(self.react.humanlike.is_enabled, "group", chat):
                return
            current = self.store.proactive_context(room)
            now = self.clock()
            local = datetime.fromtimestamp(now, _CHINA_TZ)
            if (local.hour < 8 or local.date().isoformat() != day or self._target(room) is None
                    or self.store.agent_status(room)[0] or self.store.get_kv(f"agent:{room}", "1") == "0" or not current or current[-1]["id"] != newest["id"]
                    or not self.store.reserve_proactive_send(room, claim, now)):
                return
            if await self.send(room, line, f"fm-proactive-{newest['id']}") == "sent":
                self.store.add_room_log(room, bot_id, "FM", line, created_at=self.clock())
        finally:
            self.store.finish_proactive(room, claim)

    async def run(self, action, interval: int) -> None:
        while True:
            await asyncio.sleep(interval)
            try:
                await action()
            except Exception as exc:
                print(f"[fmbot-chat-background] {action.__name__}: {type(exc).__name__}", flush=True)
