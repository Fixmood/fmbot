"""Direct OneBot v11 WebSocket driver + split-proxy + humanlike toggle/GroupGate."""
from __future__ import annotations

import asyncio
import json
import re
import uuid

import websockets

from .config import BotConfig, CredentialVault
from .persona import format_qq_reply
from .react import ReactEngine


def _format_onebot_msg(text: str) -> str:
    return re.sub(r"\[image\]\s*(https?://\S+|file://\S+)", r"[CQ:image,file=\1]", text or "").strip()


class OneBotClient:
    def __init__(self, cfg: BotConfig, vault: CredentialVault, react: ReactEngine):
        self.cfg = cfg
        self.vault = vault
        self.react = react
        self._running = False
        self._ws = None
        self._pending: dict[str, asyncio.Future] = {}
        self._loop: asyncio.AbstractEventLoop | None = None

    async def send_action(self, action: str, params: dict, timeout_s: float = 15.0) -> dict:
        if self._ws is None:
            return {"status": "failed", "error": "OneBot WS not connected"}
        echo_id = f"fm_{uuid.uuid4().hex[:10]}"
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[echo_id] = fut
        try:
            payload = {"action": action, "params": params, "echo": echo_id}
            await self._ws.send(json.dumps(payload, ensure_ascii=False))
            return await asyncio.wait_for(fut, timeout=timeout_s)
        except Exception as exc:
            return {"status": "failed", "error": str(exc)}
        finally:
            self._pending.pop(echo_id, None)

    def send_action_sync(self, action: str, params: dict, timeout_s: float = 15.0) -> dict:
        if self._loop is None or self._ws is None:
            return {"status": "failed", "error": "OneBot WS loop not running"}
        fut = asyncio.run_coroutine_threadsafe(self.send_action(action, params, timeout_s=timeout_s), self._loop)
        try:
            return fut.result(timeout=timeout_s + 2.0)
        except Exception as exc:
            return {"status": "failed", "error": str(exc)}

    def notify_owner(self, text: str) -> None:
        if not self.cfg.owner_ids or not text or self._loop is None:
            return
        msg = "\n".join(format_qq_reply(text, is_hl=False))[:1500]
        asyncio.run_coroutine_threadsafe(
            self.send_action("send_private_msg", {"user_id": int(self.cfg.owner_ids[0]), "message": msg}),
            self._loop,
        )

    def is_claimed_event(self, evt: dict) -> bool:
        if evt.get("post_type") != "message":
            return False
        uid = str(evt.get("user_id") or "")
        if uid and uid == str(self.cfg.bot_qq):
            return False
        mtype = evt.get("message_type")
        if mtype == "private":
            return uid in set(self.cfg.active_users)
        if mtype == "group":
            gid = str(evt.get("group_id") or "")
            return gid in set(self.cfg.active_groups)
        return False

    def _group_gate_pass(self, text: str) -> bool:
        if not self.cfg.group_gate_enabled:
            return False
        clean = (text or "").strip()
        if len(clean) < 4 or re.match(r"^(?:签到|打卡|[./!！])", clean):
            return False
        judge_prompt = (
            "你在旁听一个 QQ 群聊。有人发了一句并没有直接 @FM 的话。\n"
            "如果这句显然是在闲聊提问、抛梗或适合 FM 自然顺口接一句（不超过 15% 情况），只回答 `SPEAK`；否则只回答 `PASS`。\n"
            f"群友消息：{clean[:180]}"
        )
        r = self.react.llm.chat([{"role": "user", "content": judge_prompt}], tools=None, tier="fast", timeout_s=8.0)
        return "SPEAK" in str(r.get("content") or "").upper()

    def _should_handle(self, evt: dict) -> tuple[bool, str, bool]:
        if not self.is_claimed_event(evt):
            return False, "", False
        uid = str(evt.get("user_id") or "")
        is_owner = uid in set(self.cfg.owner_ids)
        mtype = evt.get("message_type")
        raw_msg = str(evt.get("raw_message") or "")
        if not raw_msg and isinstance(evt.get("message"), list):
            raw_msg = "".join(
                str((seg.get("data") or {}).get("text") or "")
                for seg in evt["message"]
                if isinstance(seg, dict) and seg.get("type") == "text"
            )
        if mtype == "group":
            gid = str(evt.get("group_id") or "")
            s_info = evt.get("sender") if isinstance(evt.get("sender"), dict) else {}
            sname = str(s_info.get("card") or s_info.get("nickname") or uid)
            if gid and raw_msg.strip():
                self.react.store.add_room_log(f"qq_group_{gid}", uid, sname, raw_msg.strip())
            addressed = f"[CQ:at,qq={self.cfg.bot_qq}]" in raw_msg or raw_msg.lower().startswith(("fm ", "fm,", "@fm"))
            cleaned = re.sub(r"\[CQ:at,qq=\d+\]", "", raw_msg).strip()
            cleaned = re.sub(r"^(?:fm[,，:：\s]+)", "", cleaned, flags=re.IGNORECASE).strip()
            if addressed:
                return True, cleaned, is_owner
            if self._group_gate_pass(cleaned):
                return True, cleaned, is_owner
            return False, "", False
        return True, raw_msg.strip(), is_owner

    async def _run_split_proxy(self) -> None:
        if not self.cfg.proxy_enabled:
            return
        headers = {"Authorization": f"Bearer {self.vault.onebot_token}"} if self.vault.onebot_token else {}

        async def _handle_legacy(legacy_ws) -> None:
            print("[fmbot-proxy] legacy cosmobot attached to split proxy", flush=True)
            try:
                async with websockets.connect(
                    self.cfg.onebot_ws_url,
                    additional_headers=headers,
                    ping_interval=20,
                    max_size=64 * 1024 * 1024,
                ) as upstream:
                    async def _up_to_down() -> None:
                        async for msg in upstream:
                            if isinstance(msg, str):
                                try:
                                    evt = json.loads(msg)
                                    if isinstance(evt, dict) and self.is_claimed_event(evt):
                                        continue
                                except Exception:
                                    pass
                            await legacy_ws.send(msg)

                    async def _down_to_up() -> None:
                        async for msg in legacy_ws:
                            await upstream.send(msg)

                    t1 = asyncio.create_task(_up_to_down())
                    t2 = asyncio.create_task(_down_to_up())
                    done, pending = await asyncio.wait([t1, t2], return_when=asyncio.FIRST_COMPLETED)
                    for p in pending:
                        p.cancel()
            except Exception as exc:
                print(f"[fmbot-proxy] disconnected ({exc})", flush=True)

        srv = await websockets.serve(_handle_legacy, self.cfg.host, self.cfg.proxy_port, max_size=64 * 1024 * 1024)
        print(f"[fmbot-proxy] split proxy listening on ws://{self.cfg.host}:{self.cfg.proxy_port}/", flush=True)
        await srv.wait_closed()

    async def run_forever(self) -> None:
        if not self.cfg.onebot_enabled:
            return
        self._running = True
        self._loop = asyncio.get_running_loop()
        asyncio.create_task(self._run_split_proxy())
        headers = {"Authorization": f"Bearer {self.vault.onebot_token}"} if self.vault.onebot_token else {}
        while self._running:
            try:
                async with websockets.connect(
                    self.cfg.onebot_ws_url,
                    additional_headers=headers,
                    ping_interval=20,
                    max_size=64 * 1024 * 1024,
                ) as ws:
                    self._ws = ws
                    print(f"[fmbot-onebot] connected to {self.cfg.onebot_ws_url}", flush=True)
                    async for raw in ws:
                        try:
                            evt = json.loads(raw)
                        except Exception:
                            continue
                        if isinstance(evt, dict) and evt.get("echo") and evt["echo"] in self._pending:
                            fut = self._pending[evt["echo"]]
                            if not fut.done():
                                fut.set_result(evt)
                            continue
                        ok, text, is_owner = await asyncio.to_thread(self._should_handle, evt)
                        if not ok or not text:
                            continue
                        asyncio.create_task(self._dispatch(evt, text, is_owner))
            except Exception as exc:
                self._ws = None
                print(f"[fmbot-onebot] reconnect in 5s ({exc})", flush=True)
                await asyncio.sleep(5)

    async def _send_reply_chunks(self, mtype: str, target_id: int, chunks: list[str]) -> None:
        for chunk in chunks:
            if mtype == "group":
                r = await self.send_action("send_group_msg", {"group_id": target_id, "message": chunk})
            else:
                r = await self.send_action("send_private_msg", {"user_id": target_id, "message": chunk})
            if r.get("status") != "ok":
                print(f"[fmbot-onebot] send error: {r}", flush=True)
            await asyncio.sleep(0.35)

    async def _dispatch(self, evt: dict, text: str, is_owner: bool) -> None:
        mtype = str(evt.get("message_type") or "private")
        uid = str(evt.get("user_id") or "")
        gid = str(evt.get("group_id") or "")
        chat_kind = "group" if mtype == "group" else "private"
        chat_id = gid if mtype == "group" else uid
        target_id = int(chat_id)
        conv_key = f"qq_group_{gid}" if mtype == "group" else f"qq_priv_{uid}"

        # Fast built-in commands for instant testing & humanlike toggle
        if is_owner and text.strip() in ("/reset", "重置对话", "清空记忆"):
            with self.react.store._lock, self.react.store._conn() as c:
                c.execute("DELETE FROM messages WHERE conv_key=?", (conv_key,))
            await self._send_reply_chunks(mtype, target_id, ["好嘞，当前会话上下文已清空"])
            return

        if is_owner and text.strip() in ("开启拟人模式", "打开拟人模式", "拟人模式开启"):
            r = self.react.humanlike.set_enabled(chat_kind, chat_id, True)
            msg = "好哒，已为你开启拟人模式，后台也同步改好啦～" if r.get("ok") else f"切换失败：{r.get('error')}"
            await self._send_reply_chunks(mtype, target_id, [msg])
            return

        if is_owner and text.strip() in ("关闭拟人模式", "退出拟人模式", "平常模式"):
            r = self.react.humanlike.set_enabled(chat_kind, chat_id, False)
            msg = "已切回标准助手模式，后台同步已关闭拟人。" if r.get("ok") else f"切换失败：{r.get('error')}"
            await self._send_reply_chunks(mtype, target_id, [msg])
            return

        def _pre_ack(ack_txt: str) -> None:
            if self._loop and ack_txt:
                asyncio.run_coroutine_threadsafe(self._send_reply_chunks(mtype, target_id, [ack_txt]), self._loop)

        res = await asyncio.to_thread(
            self.react.run,
            text,
            conv_key,
            is_owner,
            "qq",
            10,
            "smart",
            "",
            False,
            chat_kind,
            chat_id,
            uid,
            None,
            _pre_ack,
        )
        ans = str(res.get("answer") or "").strip()
        is_hl = bool(res.get("humanlike", False))
        chunks = format_qq_reply(ans, is_hl=is_hl)
        await self._send_reply_chunks(mtype, target_id, chunks)
