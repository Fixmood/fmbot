"""Direct OneBot v11 WebSocket driver with multimodal vision, reply-trigger, poke & room_logs."""
from __future__ import annotations

import asyncio
import base64
import json
import re
import time
import uuid
from collections import deque
from urllib.request import Request, urlopen

import websockets

from .config import BotConfig, CredentialVault
import threading
from .media_bridge import report_domain_event
from .persona import format_qq_reply
from .react import ReactEngine


def _format_onebot_msg(text: str) -> str:
    return re.sub(r"\[image\]\s*(https?://\S+|file://\S+)", r"[CQ:image,file=\1]", text or "").strip()


def _download_image_data_uri(url: str) -> str | None:
    u = (url or "").strip()
    if not u.startswith(("http://", "https://")):
        return None
    try:
        req = Request(u, headers={"User-Agent": "Mozilla/5.0 FMBot/1.0"})
        with urlopen(req, timeout=12.0) as resp:
            raw = resp.read(8 * 1024 * 1024)
            ctype = resp.headers.get_content_type() or "image/jpeg"
        if not raw:
            return None
        if not ctype.startswith("image/"):
            ctype = "image/jpeg"
        return f"data:{ctype};base64," + base64.b64encode(raw).decode("ascii")
    except Exception:
        return None


class OneBotClient:
    def __init__(self, cfg: BotConfig, vault: CredentialVault, react: ReactEngine):
        self.cfg = cfg
        self.vault = vault
        self.react = react
        self._running = False
        self._ws = None
        self.matrix = None
        self._pending: dict[str, asyncio.Future] = {}
        self._loop: asyncio.AbstractEventLoop | None = None
        self._sent_msg_ids: deque[str] = deque(maxlen=256)
        self._poke_cooldown: dict[str, float] = {}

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
        ptype = evt.get("post_type")
        if ptype == "notice" and evt.get("sub_type") == "poke":
            if str(evt.get("target_id") or "") != str(self.cfg.bot_qq):
                return False
            gid = str(evt.get("group_id") or "")
            uid = str(evt.get("user_id") or "")
            return (gid in set(self.cfg.active_groups)) if gid else (uid in set(self.cfg.active_users))
        if ptype != "message":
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

    def _extract_text_and_images(self, evt: dict) -> tuple[str, list[str], str]:
        raw_msg = str(evt.get("raw_message") or "")
        img_urls: list[str] = []
        reply_id = ""
        segs = evt.get("message")
        if isinstance(segs, list):
            t_parts: list[str] = []
            for seg in segs:
                if not isinstance(seg, dict):
                    continue
                st = seg.get("type")
                sd = seg.get("data") if isinstance(seg.get("data"), dict) else {}
                if st == "text":
                    t_parts.append(str(sd.get("text") or ""))
                elif st == "at":
                    t_parts.append(f"[CQ:at,qq={sd.get('qq','')}]")
                elif st == "reply":
                    reply_id = str(sd.get("id") or "")
                elif st == "image":
                    u = str(sd.get("url") or sd.get("file") or "").strip()
                    if u.startswith(("http://", "https://")):
                        img_urls.append(u)
            if not raw_msg:
                raw_msg = "".join(t_parts)
        if not img_urls and raw_msg:
            for m in re.finditer(r"\[CQ:image,[^\]]*(?:url|file)=([^,\]]+)", raw_msg):
                u = m.group(1).replace("&amp;", "&").strip()
                if u.startswith(("http://", "https://")):
                    img_urls.append(u)
        if not reply_id and raw_msg:
            mr = re.search(r"\[CQ:reply,id=(-?\d+)\]", raw_msg)
            if mr:
                reply_id = mr.group(1)
        clean_raw = re.sub(r"\[CQ:(?:image|reply|face),[^\]]*\]", "", raw_msg).strip()
        return clean_raw, img_urls[:3], reply_id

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

    def _should_handle(self, evt: dict) -> tuple[bool, str, bool, list[str]]:
        if evt.get("post_type") != "message" or not self.is_claimed_event(evt):
            return False, "", False, []
        uid = str(evt.get("user_id") or "")
        is_owner = uid in set(self.cfg.owner_ids)
        mtype = evt.get("message_type")
        clean_raw, img_urls, reply_id = self._extract_text_and_images(evt)
        log_txt = clean_raw + (" [图片]" if img_urls and "[图片]" not in clean_raw else "")

        if mtype == "group":
            gid = str(evt.get("group_id") or "")
            s_info = evt.get("sender") if isinstance(evt.get("sender"), dict) else {}
            sname = str(s_info.get("card") or s_info.get("nickname") or uid)
            if gid and log_txt.strip():
                self.react.store.add_room_log(f"qq_group_{gid}", uid, sname, log_txt.strip())
                threading.Thread(target=report_domain_event, args=(self.cfg, "qq", gid, uid, sname, log_txt.strip(), str(evt.get("message_id") or "")), daemon=True).start()

            addressed = (
                f"[CQ:at,qq={self.cfg.bot_qq}]" in clean_raw
                or bool(re.match(r"^(?:@?(?:fm(?:bot)?))(?:$|[\s,:，：?!？！~～]|[^\x00-\x7f])", clean_raw, flags=re.IGNORECASE))
                or (bool(reply_id) and reply_id in self._sent_msg_ids)
            )
            cleaned = re.sub(r"\[CQ:at,qq=\d+\]", "", clean_raw).strip()
            if re.match(r"^(?:@?(?:fm(?:bot)?))(?:$|[\s,:，：?!？！~～]|[^\x00-\x7f])", cleaned, flags=re.IGNORECASE):
                cleaned = re.sub(r"^(?:@?(?:fm(?:bot)?))[,，:：\s]*", "", cleaned, count=1, flags=re.IGNORECASE).strip()
            if addressed:
                if not cleaned and img_urls:
                    cleaned = "请看一下图片内容"
                return bool(cleaned), cleaned, is_owner, img_urls
            if cleaned and self._group_gate_pass(cleaned):
                return True, cleaned, is_owner, img_urls
            return False, "", False, []

        text_out = clean_raw.strip() or ("请看一下图片内容" if img_urls else "")
        return bool(text_out), text_out, is_owner, img_urls

    async def _handle_poke(self, evt: dict) -> None:
        if not self.is_claimed_event(evt):
            return
        uid = str(evt.get("user_id") or "")
        gid = str(evt.get("group_id") or "")
        if not uid or uid == str(self.cfg.bot_qq):
            return
        key = f"g:{gid}" if gid else f"u:{uid}"
        now = time.time()
        if now - self._poke_cooldown.get(key, 0.0) < 60.0:
            return
        self._poke_cooldown[key] = now
        reply_txt = f"[CQ:at,qq={uid}] 干嘛戳我呀～有事直接叫我就行" if gid else "干嘛戳我呀～有事直接吩咐我就行"
        if gid:
            await self.send_action("send_group_msg", {"group_id": int(gid), "message": reply_txt})
        else:
            await self.send_action("send_private_msg", {"user_id": int(uid), "message": reply_txt})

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
                        if isinstance(evt, dict) and evt.get("post_type") == "notice" and evt.get("sub_type") == "poke":
                            asyncio.create_task(self._handle_poke(evt))
                            continue
                        ok, text, is_owner, img_urls = await asyncio.to_thread(self._should_handle, evt)
                        if not ok or not text:
                            continue
                        asyncio.create_task(self._dispatch(evt, text, is_owner, img_urls))
            except Exception as exc:
                self._ws = None
                print(f"[fmbot-onebot] reconnect in 5s ({exc})", flush=True)
                await asyncio.sleep(5)

    @staticmethod
    def _parse_cq_segments(text: str) -> list[dict]:
        segs: list[dict] = []
        pos = 0
        for m in re.finditer(r"\[CQ:image,file=([^\]]+)\]", text or ""):
            if m.start() > pos:
                t = text[pos:m.start()]
                if t.strip():
                    segs.append({"type": "text", "data": {"text": t.strip()}})
            f = m.group(1).strip()
            if f:
                segs.append({"type": "image", "data": {"file": f}})
            pos = m.end()
        tail = (text or "")[pos:]
        if tail.strip():
            segs.append({"type": "text", "data": {"text": tail.strip()}})
        return segs

    @staticmethod
    def _should_collapse_forward(chunks: list[str]) -> bool:
        joined = "\n\n".join(c for c in chunks if c and c.strip())
        if not joined:
            return False
        img_cnt = len(re.findall(r"\[CQ:image,file=[^\]]+\]", joined))
        if img_cnt >= 2:
            return True
        plain = re.sub(r"\[CQ:[^\]]+\]", "", joined).strip()
        if len(plain) > 700:
            return True
        if len([ln for ln in plain.splitlines() if ln.strip()]) >= 18:
            return True
        return False

    def _build_forward_nodes(self, chunks: list[str]) -> list[dict]:
        merged = "\n\n".join(c.strip() for c in chunks if c and c.strip())
        segs = self._parse_cq_segments(merged)
        if not segs:
            return []
        return [{
            "type": "node",
            "data": {
                "name": "FM",
                "uin": str(self.cfg.bot_qq or "10000"),
                "content": segs,
            },
        }]

    async def _send_reply_chunks(self, mtype: str, target_id: int, chunks: list[str], allow_forward: bool = True) -> None:
        if allow_forward and self._should_collapse_forward(chunks):
            nodes = self._build_forward_nodes(chunks)
            if nodes:
                action = "send_group_forward_msg" if mtype == "group" else "send_private_forward_msg"
                key = "group_id" if mtype == "group" else "user_id"
                r = await self.send_action(action, {key: target_id, "messages": nodes})
                if isinstance(r, dict) and r.get("status") == "ok":
                    mid = str(((r.get("data") or {}).get("message_id")) or "")
                    if mid:
                        self._sent_msg_ids.append(mid)
                    return
                print(f"[fmbot-onebot] forward fallback ({action}): {r}", flush=True)

        for chunk in chunks:
            if mtype == "group":
                r = await self.send_action("send_group_msg", {"group_id": target_id, "message": chunk})
            else:
                r = await self.send_action("send_private_msg", {"user_id": target_id, "message": chunk})
            if isinstance(r, dict):
                mid = str(((r.get("data") or {}).get("message_id")) or "")
                if mid:
                    self._sent_msg_ids.append(mid)
                if r.get("status") != "ok":
                    print(f"[fmbot-onebot] send error: {r}", flush=True)
            await asyncio.sleep(0.35)

    async def _dispatch(self, evt: dict, text: str, is_owner: bool, img_urls: list[str] | None = None) -> None:
        mtype = str(evt.get("message_type") or "private")
        uid = str(evt.get("user_id") or "")
        gid = str(evt.get("group_id") or "")
        chat_kind = "group" if mtype == "group" else "private"
        chat_id = gid if mtype == "group" else uid
        target_id = int(chat_id)
        conv_key = f"qq_group_{gid}" if mtype == "group" else f"qq_priv_{uid}"
        sender_obj = evt.get("sender") if isinstance(evt.get("sender"), dict) else {}
        sender_nick = str(sender_obj.get("card") or sender_obj.get("nickname") or "").strip()

        quick = self.react.try_quick_command(text, conv_key, is_owner, chat_kind, chat_id)
        if quick is not None:
            await self._send_reply_chunks(mtype, target_id, [quick])
            return

        data_uris: list[str] = []
        for iu in (img_urls or []):
            du = await asyncio.to_thread(_download_image_data_uri, iu)
            if du:
                data_uris.append(du)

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
            data_uris,
            "主人 Fixmood(Fix哥)" if is_owner else sender_nick,
        )
        ans = str(res.get("answer") or "").strip()
        is_hl = bool(res.get("humanlike", False))
        if ans and mtype == "group":
            self.react.store.add_room_log(conv_key, str(self.cfg.bot_qq or "fm"), "FM", ans)
        chunks = format_qq_reply(ans, is_hl=is_hl)
        await self._send_reply_chunks(mtype, target_id, chunks)
        if ans and mtype == "group" and self.matrix is not None:
            for room_id, b_gid in (self.cfg.matrix_qq_bridges or {}).items():
                if str(b_gid).strip() == gid:
                    try:
                        await asyncio.to_thread(self.matrix.send_text_sync, room_id, ans, "", True)
                    except Exception as exc:
                        print(f"[fmbot-qq-mx] mirror error: {exc}", flush=True)
