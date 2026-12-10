"""Direct OneBot v11 WebSocket driver with multimodal vision, reply-trigger, poke & room_logs."""
from __future__ import annotations

import asyncio
import base64
from concurrent.futures import ThreadPoolExecutor
import json
import re
import sqlite3
import subprocess
import time
import uuid
from contextlib import nullcontext
from typing import TYPE_CHECKING
from urllib.request import Request, urlopen

import websockets

from .model_management import format_codex_quota
from .chat_commands import chat_command, dispatch_chat_command, halt_task, registered_trigger, repeat_text, room_online, task_halt, progress_request, task_progress
from .chat_control import decode_huma, deletion_match, fix_codes, guarded_bot, huma_annotation
from .config import BotConfig, CredentialVault
import threading
from .media_bridge import archive_image, report_domain_event, to_cq_image
from .persona import format_qq_reply
from .typing_quick import dispatch_typing_quick, is_typing_score, typing_quick_command

if TYPE_CHECKING:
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


def _cq_image_fields(raw: str):
    for match in re.finditer(r"\[CQ:image,([^\]]*)\]", raw):
        fields = dict(part.split("=", 1) for part in match[1].split(",") if "=" in part)
        yield {key: value.replace("&#44;", ",").replace("&#91;", "[").replace("&#93;", "]")
               .replace("&amp;", "&") for key, value in fields.items()}


_ARCHIVE_WORKERS = ThreadPoolExecutor(max_workers=4, thread_name_prefix="fm-image-archive")


_LIKE_PHRASE_RE = re.compile(
    r"^(?:请|麻烦|帮忙|帮我|给我|给我也|能|可以)?(?:点个?|回个?|互|刷)?(?:名片)?赞(?:我|一下|一个|一哈|好吗)?(?:啊|呀|吧|呢|啦|嘛|哦|谢谢|感谢|plz|[!！~～?？。])*$",
    re.IGNORECASE,
)
_CQ_AT_RE = re.compile(r"\[CQ:at,qq=([^,\]]*)(?:,[^\]]*)?\]")
_QQ_ID_RE = re.compile(r"[1-9][0-9]*")


def _is_pure_like_request(text: str) -> bool:
    """Detect concise standalone like requests like '赞我' or '帮我点个赞' without false-triggering normal chat."""
    s = re.sub(r"\[CQ:[^\]]+\]", "", text or "")
    s = re.sub(r"^(?:@?(?:fm(?:bot)?))[,，:：\s]*", "", s.strip(), flags=re.IGNORECASE)
    s = re.sub(r"\s+", "", s)
    if not s or len(s) > 16:
        return False
    if s in ("赞我", "赞赞我", "求赞", "互赞", "回赞", "名片赞", "点赞", "点个赞", "给我点赞", "帮我点赞", "帮我赞", "赞一下"):
        return True
    return len(s) >= 2 and s != "赞啊" and s != "赞哦" and bool(_LIKE_PHRASE_RE.fullmatch(s))


def _mentioned_qqs(evt: dict, raw_text: str) -> list[str]:
    segments = evt.get("message")
    if isinstance(segments, list):
        mentions = []
        for segment in segments:
            if isinstance(segment, dict) and segment.get("type") == "at":
                data = segment.get("data")
                mentions.append(str(data.get("qq", "")) if isinstance(data, dict) else "")
        if any(qq == "all" or _QQ_ID_RE.fullmatch(qq) for qq in mentions):
            return mentions
        return _CQ_AT_RE.findall(raw_text) or mentions
    return _CQ_AT_RE.findall(raw_text)


def _log_like_skip(gid: str, uid: str, target: str, reason: str) -> None:
    print(
        f"[fmbot-onebot] card_like group={gid or '-'} sender={uid or '-'} "
        f"target={target or '-'} reason={reason}",
        flush=True,
    )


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
        self._poke_cooldown: dict[str, float] = {}
        self._gate_cooldown: dict[str, float] = {}
        self._daily_liked: dict[str, set[str]] = {}
        self._liking: set[str] = set()
        self._event_handlers = self
        self._event_scope = nullcontext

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
            result = fut.result(timeout=timeout_s + 2.0)
        except Exception as exc:
            return {"status": "failed", "error": str(exc)}
        if result.get("status") == "ok" and action in (
            "send_group_msg", "send_group_forward_msg", "send_private_msg", "send_private_forward_msg",
        ):
            group = action in ("send_group_msg", "send_group_forward_msg")
            chat = params.get("group_id" if group else "user_id")
            data = result.get("data")
            if chat and isinstance(data, dict) and data.get("message_id"):
                self.react.store.record_sent(f"qq_{'group' if group else 'priv'}_{chat}", str(data["message_id"]))
        return result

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
        if not uid or uid == str(self.cfg.bot_qq):
            return False
        mtype = evt.get("message_type")
        if mtype == "private":
            return uid in set(self.cfg.active_users)
        if mtype == "group":
            gid = str(evt.get("group_id") or "")
            return gid in set(self.cfg.active_groups)
        return False

    def _extract_text_and_images(self, evt: dict) -> tuple[str, list[str], str]:
        raw_msg = str(evt.get("raw_message") or (evt.get("message") if isinstance(evt.get("message"), str) else "") or "")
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
            for fields in _cq_image_fields(raw_msg):
                u = (fields.get("url") or fields.get("file") or "").strip()
                if u.startswith(("http://", "https://")):
                    img_urls.append(u)
        if not reply_id and raw_msg:
            mr = re.search(r"\[CQ:reply,id=(-?\d+)\]", raw_msg)
            if mr:
                reply_id = mr.group(1)
        fwd_id = ""
        if isinstance(segs, list):
            for seg in segs:
                if isinstance(seg, dict) and seg.get("type") == "forward":
                    sd = seg.get("data") if isinstance(seg.get("data"), dict) else {}
                    fwd_id = str(sd.get("id") or sd.get("res_id") or "").strip()
                    if fwd_id:
                        break
        if not fwd_id and raw_msg:
            mf = re.search(r"\[CQ:forward,id=([^,\]]+)\]", raw_msg)
            if mf:
                fwd_id = mf.group(1).strip()
        if fwd_id:
            evt["_fm_forward_id"] = fwd_id
        clean_raw = re.sub(r"\[CQ:(?:image|reply|face|forward),[^\]]*\]", "", raw_msg).strip()
        return clean_raw, img_urls[:4], reply_id

    def _group_gate_pass(self, text: str, gid: str = "") -> bool:
        is_hl = bool(gid and self.react.humanlike.is_enabled("group", gid))
        if not is_hl:
            return False
        clean = (text or "").strip()
        if len(clean) < 4 or re.match(r"^(?:签到|打卡|[./!！])", clean):
            return False
        now = time.time()
        last = float(self._gate_cooldown.get(gid or "default", 0.0))
        if now - last < 300.0:
            return False
        ctx_lines = ""
        if gid:
            logs = self.react.store.recent_room_logs(f"qq_group_{gid}", limit=5)
            if logs:
                ctx_lines = "\n".join(f"{lg.get('sender_name')}: {str(lg.get('text') or '')[:80]}" for lg in logs)
        judge_prompt = (
            "你在旁听一个 QQ 群聊。有人发了一句并没有直接 @FM 的话。\n"
            "只有在你完全看懂上下文、且这句明显适合甜甜机灵地吃瓜接一句（占比不到 10%，吵架/严肃讨论/无梗自述/看不懂一律 PASS）时，才回答 `SPEAK`；否则只回答 `PASS`。\n"
            + (f"最近群聊：\n{ctx_lines}\n" if ctx_lines else "")
            + f"最新消息：{clean[:180]}"
        )
        r = self.react.llm.chat([{"role": "user", "content": judge_prompt}], tools=None, tier="fast", timeout_s=8.0)
        ok = "SPEAK" in str(r.get("content") or "").upper()
        if ok and gid:
            self._gate_cooldown[gid] = now
        return ok

    def _should_handle(self, evt: dict) -> tuple[bool, str, bool, list[str]]:
        if evt.get("post_type") == "notice" and evt.get("notice_type") in ("group_recall", "friend_recall"):
            group = evt.get("notice_type") == "group_recall"
            sender = str(evt.get("user_id") or "")
            chat = str(evt.get("group_id") or "") if group else sender
            message_id = str(evt.get("message_id") or "")
            if chat in (self.cfg.active_groups if group else self.cfg.active_users) and sender and message_id:
                room = f"qq_{'group' if group else 'priv'}_{chat}"
                self.react.store.stop_agents(room, sender=sender, message_id=message_id)
            return False, "", False, []
        if evt.get("post_type") != "message" or not self.is_claimed_event(evt):
            return False, "", False, []
        uid = str(evt.get("user_id") or "")
        is_owner = uid in set(self.cfg.owner_ids)
        mtype = evt.get("message_type")
        clean_raw, img_urls, reply_id = self._extract_text_and_images(evt)
        if guarded_bot(self.react.store, uid):
            return False, "", False, []
        if mtype == "group" and evt.get("message_id") and deletion_match(self.cfg, clean_raw):
            evt["_fm_delete_inbound"] = True
            return True, clean_raw, is_owner, []
        if reply_id:
            evt["_fm_reply_id"] = reply_id
        gid = str(evt.get("group_id") or "")
        online = mtype != "group" or room_online(self.react.store, f"qq_group_{gid}")
        if mtype == "group" and gid:
            log_txt = (clean_raw + (" [图片]" if img_urls and "[图片]" not in clean_raw else "")).strip()
            if log_txt:
                sender = evt.get("sender") if isinstance(evt.get("sender"), dict) else {}
                sender_name = str(sender.get("card") or sender.get("nickname") or uid)
                log_id = self.react.store.add_room_log(f"qq_group_{gid}", uid, sender_name, log_txt, image_urls=img_urls)
                if img_urls and log_id:
                    _ARCHIVE_WORKERS.submit(self._archive_room_images, log_id, img_urls)
                if not online or not is_typing_score(clean_raw):
                    threading.Thread(
                        target=report_domain_event,
                        args=(self.cfg, "qq", gid, uid, sender_name, log_txt, str(evt.get("message_id") or "")),
                        daemon=True,
                    ).start()
        command_text = _CQ_AT_RE.sub("", clean_raw).strip()
        if is_owner and online and (
            (mtype == "group" and gid in self.cfg.active_groups) or mtype == "private"
        ) and re.search(r"codex", command_text, re.IGNORECASE) and re.search(
            r"额度|用量|限额|配额|余额|还剩|重置|quota", command_text, re.IGNORECASE
        ) and not re.search(
            r"全部|所有|各家|各平台|deepseek|tavily|weilai|botcf|深度求索", command_text, re.IGNORECASE
        ):
            evt["_fm_codex_quota"] = True
            return True, command_text, is_owner, []
        command = chat_command(command_text)
        if command is not None:
            evt["_fm_admin_command"] = command
            return True, command_text, is_owner, []
        if progress_request(command_text):
            evt["_fm_progress"] = True
            return True, command_text, is_owner, []
        if is_owner and command_text == "/stop":
            return True, command_text, is_owner, []
        if not online:
            return False, "", False, []
        if command_text == "fix":
            evt["_fm_huma_annotate"] = True
            return True, command_text, is_owner, []
        codes = fix_codes(command_text)
        if codes is not None:
            evt["_fm_huma_codes"] = codes
            return True, command_text, is_owner, []
        if mtype == "group":
            room = f"qq_group_{gid}"
            mentions = _mentioned_qqs(evt, clean_raw)
            trigger = registered_trigger(self.react.store, room, command_text)
            addressed = (
                trigger is not None or str(self.cfg.bot_qq) in mentions
                or bool(re.match(r"^(?:@?(?:fm(?:bot)?))(?:$|[\s,:，：?!？！~～]|[^\x00-\x7f])", clean_raw, flags=re.IGNORECASE))
                or self.react.store.is_bot_reply(f"qq_group_{gid}", reply_id)
            )
            cleaned = _CQ_AT_RE.sub("", clean_raw).strip()
            if re.match(r"^(?:@?(?:fm(?:bot)?))(?:$|[\s,:，：?!？！~～]|[^\x00-\x7f])", cleaned, flags=re.IGNORECASE):
                cleaned = re.sub(r"^(?:@?(?:fm(?:bot)?))[,，:：\s]*", "", cleaned, count=1, flags=re.IGNORECASE).strip()
            if trigger is not None:
                cleaned = trigger
            if addressed and progress_request(cleaned):
                evt["_fm_progress"] = True
                return True, cleaned, is_owner, []
            halt = task_halt(cleaned) if addressed else ""
            if halt:
                evt["_fm_task_halt"] = halt
                return True, cleaned, is_owner, []
            targets = [qq for qq in mentions if qq != str(self.cfg.bot_qq)]
            bare_like = cleaned == "赞"
            if bare_like or _is_pure_like_request(clean_raw):
                if len(targets) > 1:
                    _log_like_skip(gid, uid, ",".join(qq for qq in targets if _QQ_ID_RE.fullmatch(qq)), "multiple_targets")
                    return False, "", False, []
                if targets and not _QQ_ID_RE.fullmatch(targets[0]):
                    _log_like_skip(gid, uid, "", "invalid_target")
                    return False, "", False, []
                if targets or addressed or not bare_like:
                    evt["_fm_like_target"] = targets[0] if targets else uid
                    evt["_fm_addressed"] = addressed
                    return True, cleaned or clean_raw, is_owner, []
                _log_like_skip(gid, uid, "", "missing_target")
            if addressed or not mentions or is_typing_score(clean_raw):
                typing_command = typing_quick_command(cleaned, addressed=addressed)
                if typing_command is not None:
                    evt["_fm_typing_command"] = typing_command
                    return True, cleaned, is_owner, []
            agent_enabled = self.react.store.get_kv(f"agent:{room}", "1") != "0"
            humanlike_enabled = self.react.humanlike.is_enabled("group", gid)
            followup = agent_enabled and humanlike_enabled and not addressed and not mentions and (cleaned or img_urls) and (
                self.react.store.ingress.pending(room, uid) or self.react.store.claim_followup(room, uid)
            )
            if agent_enabled and (addressed or followup):
                evt["_fm_addressed"] = addressed
                evt["_fm_followup"] = followup
                if not cleaned and img_urls:
                    cleaned = "请看一下图片内容"
                return bool(cleaned), cleaned, is_owner, img_urls
            if cleaned and not mentions and not img_urls and not reply_id and clean_raw == cleaned:
                if self.react.store.get_kv(f"repeat:qq_group_{gid}") == "1":
                    evt["_fm_repeat_candidate"] = True
                    return True, cleaned, is_owner, []
            if agent_enabled and cleaned and self._group_gate_pass(cleaned, gid=gid):
                return True, cleaned, is_owner, img_urls
            return False, "", False, []

        if _is_pure_like_request(clean_raw):
            evt["_fm_like_target"] = uid
            evt["_fm_addressed"] = True
        elif mtype == "private":
            halt = task_halt(re.sub(r"^@?fm(?:bot)?[,，:：\s]*", "", command_text, flags=re.IGNORECASE))
            if halt:
                evt["_fm_task_halt"] = halt
                return True, command_text, is_owner, []
            typing_command = typing_quick_command(command_text, addressed=True)
            if typing_command is not None:
                evt["_fm_typing_command"] = typing_command
                return True, command_text, is_owner, []
        text_out = clean_raw.strip() or ("请看一下图片内容" if img_urls else "")
        return bool(text_out), text_out, is_owner, img_urls

    async def _handle_poke(self, evt: dict) -> None:
        if not self.is_claimed_event(evt):
            return
        uid = str(evt.get("user_id") or "")
        gid = str(evt.get("group_id") or "")
        if not uid or uid == str(self.cfg.bot_qq):
            return
        if guarded_bot(self.react.store, uid):
            return
        if gid and (not room_online(self.react.store, f"qq_group_{gid}")
                    or self.react.store.get_kv(f"capability:qq_group_{gid}:poke", "1") == "0"):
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
                                    if isinstance(evt, dict) and self._event_handlers.is_claimed_event(evt):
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

    async def _receive_events(self, queue: asyncio.Queue) -> None:
        while True:
            evt = await queue.get()
            try:
                with self._event_scope():
                    handlers = self._event_handlers
                    if evt.get("post_type") == "notice" and evt.get("sub_type") == "poke":
                        asyncio.create_task(handlers._handle_poke(evt))
                    else:
                        ok, text, is_owner, images = await asyncio.to_thread(handlers._should_handle, evt)
                        if ok and text:
                            asyncio.create_task(handlers._dispatch(evt, text, is_owner, images))
            except Exception as exc:
                print(f"[fmbot-onebot] event processing failed: {exc}", flush=True)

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
                    queues = [asyncio.Queue(maxsize=128) for _ in range(4)]
                    workers = [asyncio.create_task(self._receive_events(queue)) for queue in queues]
                    try:
                        async for raw in ws:
                            try:
                                evt = json.loads(raw)
                            except ValueError:
                                continue
                            if not isinstance(evt, dict):
                                continue
                            echo = evt.get("echo")
                            if echo and echo in self._pending:
                                fut = self._pending[echo]
                                if not fut.done():
                                    fut.set_result(evt)
                                continue
                            queue = queues[hash(str(evt.get("group_id") or evt.get("user_id") or "")) % len(queues)]
                            try:
                                queue.put_nowait(evt)
                            except asyncio.QueueFull:
                                print("[fmbot-onebot] inbound queue full, message skipped", flush=True)
                    finally:
                        for worker in workers:
                            worker.cancel()
                        await asyncio.gather(*workers, return_exceptions=True)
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
        room = f"qq_{'group' if mtype == 'group' else 'priv'}_{target_id}"
        if allow_forward and self._should_collapse_forward(chunks):
            nodes = self._build_forward_nodes(chunks)
            if nodes:
                action = "send_group_forward_msg" if mtype == "group" else "send_private_forward_msg"
                key = "group_id" if mtype == "group" else "user_id"
                r = await self.send_action(action, {key: target_id, "messages": nodes})
                if isinstance(r, dict) and r.get("status") == "ok":
                    mid = str(((r.get("data") or {}).get("message_id")) or "")
                    if mid:
                        self.react.store.record_sent(room, mid)
                    return
                print(f"[fmbot-onebot] forward fallback ({action}): {r}", flush=True)

        for chunk in chunks:
            if mtype == "group":
                r = await self.send_action("send_group_msg", {"group_id": target_id, "message": chunk})
            else:
                r = await self.send_action("send_private_msg", {"user_id": target_id, "message": chunk})
            if isinstance(r, dict):
                mid = str(((r.get("data") or {}).get("message_id")) or "")
                if mid and r.get("status") == "ok":
                    self.react.store.record_sent(room, mid)
                if r.get("status") != "ok":
                    print(f"[fmbot-onebot] send error: {r}", flush=True)
            await asyncio.sleep(0.35)

    async def _fetch_forward_summary(self, fwd_id: str) -> tuple[str, list[str]]:
        if not fwd_id:
            return "", []
        resp = await self.send_action("get_forward_msg", {"id": fwd_id}, timeout_s=8.0)
        if not (isinstance(resp, dict) and resp.get("status") == "ok"):
            resp = await self.send_action("get_forward_msg", {"message_id": fwd_id}, timeout_s=8.0)
        if not (isinstance(resp, dict) and resp.get("status") == "ok"):
            return "", []
        data = resp.get("data") if isinstance(resp.get("data"), dict) else {}
        nodes = data.get("messages") or data.get("message") or []
        if not isinstance(nodes, list):
            return "", []
        lines: list[str] = []
        imgs: list[str] = []
        for nd in nodes[:6]:
            if not isinstance(nd, dict):
                continue
            nd_data = nd.get("data") if isinstance(nd.get("data"), dict) else nd
            snd = nd_data.get("sender") if isinstance(nd_data.get("sender"), dict) else {}
            who = str(nd_data.get("name") or snd.get("card") or snd.get("nickname") or nd_data.get("uin") or "成员").strip()
            fake_evt = {"message": nd_data.get("content") or nd_data.get("message") or "", "raw_message": ""}
            ntxt, nimgs, _ = self._extract_text_and_images(fake_evt)
            for u in nimgs:
                if u not in imgs and len(imgs) < 4:
                    imgs.append(u)
            if ntxt:
                lines.append(f"{who}: {ntxt[:220]}")
            elif nimgs:
                lines.append(f"{who}: [图片]")
        return "\n".join(lines), imgs

    def _archive_room_images(self, log_id: int, urls: list[str]) -> None:
        archived = []
        for url in urls:
            ref = ""
            for attempt in range(3):
                if attempt:
                    time.sleep(attempt)
                try:
                    uri = _download_image_data_uri(url)
                    if uri:
                        data = base64.b64decode(uri.split(",", 1)[1])
                    else:
                        result = subprocess.run(
                            ["curl", "-4", "-fsSL", "--proto", "=https,http", "--proto-redir", "=https,http",
                             "--connect-timeout", "4", "--max-time", "9", "--max-filesize", "8388608", "--", url],
                            capture_output=True, timeout=10,
                        )
                        data = result.stdout if result.returncode == 0 else b""
                    ref = archive_image(self.cfg, data)
                except (OSError, ValueError, sqlite3.Error, subprocess.TimeoutExpired) as exc:
                    print(f"[fmbot-onebot] archive image failed: {type(exc).__name__}", flush=True)
                if ref:
                    break
            if not ref:
                print(f"[fmbot-onebot] archive image unavailable log_id={log_id}", flush=True)
            archived.append(ref or url)
        self.react.store.set_room_log_images(log_id, archived)

    async def _fetch_quoted_context(self, reply_id: str) -> tuple[str, list[str]]:
        if not reply_id:
            return "", []
        mid: int | str = int(reply_id) if reply_id.lstrip("-").isdigit() else reply_id
        resp = await self.send_action("get_msg", {"message_id": mid}, timeout_s=8.0)
        if not (isinstance(resp, dict) and resp.get("status") == "ok"):
            return "", []
        d = resp.get("data") if isinstance(resp.get("data"), dict) else {}
        if not d:
            return "", []
        snd = d.get("sender") if isinstance(d.get("sender"), dict) else {}
        q_who = str(snd.get("card") or snd.get("nickname") or snd.get("user_id") or "原发送者").strip()
        q_evt = {"message": d.get("message"), "raw_message": d.get("raw_message") or ""}
        q_txt, q_imgs, _ = self._extract_text_and_images(q_evt)
        message = q_evt["message"]
        if isinstance(message, list):
            attachments = [seg["data"] for seg in message if isinstance(seg, dict)
                           and seg.get("type") == "image" and isinstance(seg.get("data"), dict)]
        else:
            attachments = list(_cq_image_fields(str(q_evt["raw_message"] or message or "")))
        for attachment in attachments[:4]:
            if len(q_imgs) >= 4:
                break
            file_id = str(attachment.get("file") or "").strip()
            location = str(attachment.get("url") or file_id).strip()
            if location.startswith(("https://", "http://")) or not file_id:
                continue
            resolved = await self.send_action("get_image", {"file": file_id}, timeout_s=5.0)
            info = resolved.get("data")
            if resolved.get("status") == "ok" and isinstance(info, dict):
                url = str(info.get("url") or "").strip()
                if url.startswith(("https://", "http://")) and url not in q_imgs:
                    q_imgs.append(url)
        fwd_id = str(q_evt.get("_fm_forward_id") or "")
        if fwd_id:
            ftxt, fimgs = await self._fetch_forward_summary(fwd_id)
            if ftxt:
                q_txt = (q_txt + "\n" + ftxt).strip()
            for u in fimgs:
                if u not in q_imgs and len(q_imgs) < 4:
                    q_imgs.append(u)
        if q_txt and q_imgs:
            ctx_line = f"[引用 {q_who} 的消息（附带 {len(q_imgs)} 张图片）：{q_txt[:800]}]"
        elif attachments:
            ctx_line = f"[引用 {q_who} 的消息（原图未能取回）：{q_txt[:800]}]"
        elif q_txt:
            ctx_line = f"[引用 {q_who} 的消息：{q_txt[:800]}]"
        elif q_imgs:
            ctx_line = f"[引用 {q_who} 发送的 {len(q_imgs)} 张图片]"
        else:
            ctx_line = ""
        return ctx_line, q_imgs

    async def _dispatch_typing_quick(self, command: dict, target_id: int, ctx: dict) -> None:
        is_group = ctx["chat_kind"] == "group"
        target = {"group_id" if is_group else "user_id": target_id}
        room = ctx["conv_key"]

        async def send(message):
            # Ranking images use merged-forward nodes; ordinary content remains literal.
            literal = command.get("action", "").startswith("novel_") or "[CQ:" in message
            segments = [{"type": "text", "data": {"text": message}}] if literal else message
            sent = await self.send_action("send_group_msg" if is_group else "send_private_msg",
                                          {**target, "message": segments})
            data = sent.get("data")
            if sent.get("status") != "ok":
                print(f"[fmbot-onebot] typing quick send failed room={room}", flush=True)
                return ""
            message_id = str(data.get("message_id") or "") if isinstance(data, dict) else ""
            if message_id:
                self.react.store.record_sent(room, message_id)
            return message_id

        async def recall(message_id):
            if not re.fullmatch(r"-?[0-9]+", message_id):
                return False
            result = await self.send_action("delete_msg", {"message_id": int(message_id)})
            return result.get("status") == "ok"

        async def forward(entries):
            nodes = []
            for title, url in entries:
                content = [{"type": "text", "data": {"text": title + ("\n" if url else "")}}]
                if url:
                    content.append({"type": "image", "data": {"file": url}})
                nodes.append({"type": "node", "data": {
                    "name": "FM", "uin": str(self.cfg.bot_qq or "10000"), "content": content,
                }})
            result = await self.send_action("send_group_forward_msg" if is_group else "send_private_forward_msg",
                                            {**target, "messages": nodes}, timeout_s=45.0)
            if result.get("status") != "ok":
                return False
            data = result.get("data")
            if isinstance(data, dict) and data.get("message_id"):
                self.react.store.record_sent(room, str(data["message_id"]))
            return True

        await dispatch_typing_quick(self.react.tools, command, ctx, send, recall, forward)

    async def _like_target_label(self, gid: str, uid: str, known_name: str) -> str:
        name = known_name
        if not name and gid:
            result = await self.send_action(
                "get_group_member_info", {"group_id": int(gid), "user_id": int(uid)}, timeout_s=3.0,
            )
            member = result.get("data") if result.get("status") == "ok" else None
            if isinstance(member, dict):
                name = str(member.get("card") or "").strip() or str(member.get("nickname") or "").strip()
        if not name:
            return f"QQ {uid}"
        return name.replace("&", "&amp;").replace("[", "&#91;").replace("]", "&#93;")

    async def _dispatch(self, evt: dict, text: str, is_owner: bool, img_urls: list[str] | None = None) -> None:
        mtype = str(evt.get("message_type") or "private")
        uid = str(evt.get("user_id") or "")
        gid = str(evt.get("group_id") or "")
        chat_kind = "group" if mtype == "group" else "private"
        chat_id = gid if mtype == "group" else uid
        target_id = int(chat_id)
        conv_key = f"qq_group_{gid}" if mtype == "group" else f"qq_priv_{uid}"
        sender_obj = evt.get("sender") if isinstance(evt.get("sender"), dict) else {}
        sender_nick = str(sender_obj.get("card") or "").strip() or str(sender_obj.get("nickname") or "").strip()

        if evt.get("_fm_delete_inbound"):
            mid = str(evt.get("message_id") or "")
            if mid.lstrip("-").isdigit():
                await self.send_action("delete_msg", {"message_id": int(mid)})
            return
        if evt.get("_fm_huma_annotate"):
            reply = str(evt.get("_fm_reply_id") or "")
            answer = "请引用当前会话中的文字后发送 fix。"
            if reply.lstrip("-").isdigit():
                response = await self.send_action("get_msg", {"message_id": int(reply)}, timeout_s=8)
                data = response.get("data") or {}
                same_chat = (str(data.get("group_id") or "") == gid if gid else
                             data.get("message_type") == "private" and uid in {
                                 str(data.get("user_id") or ""), str(data.get("target_id") or ""),
                             })
                if response.get("status") == "ok" and same_chat:
                    text, _, _ = self._extract_text_and_images(data)
                    if text:
                        try:
                            image, mime = await asyncio.to_thread(huma_annotation, self.cfg, text)
                            answer = to_cq_image(image) if image and mime.startswith("image/") else "虎码标注图生成失败。"
                        except (OSError, ValueError):
                            answer = "虎码标注图生成失败。"
            await self._send_reply_chunks(mtype, target_id, [answer])
            return

        if "_fm_huma_codes" in evt:
            answer = await asyncio.to_thread(decode_huma, self.cfg, evt["_fm_huma_codes"], is_owner)
            await self._send_reply_chunks(mtype, target_id, [answer])
            return

        if evt.get("_fm_codex_quota") and is_owner and uid in self.cfg.owner_ids:
            result = await asyncio.to_thread(
                self.react.tools.execute, "account_balance", {"target": "codex"}, {"is_owner": True}
            )
            await self._send_reply_chunks(mtype, target_id, [format_codex_quota(result)])
            return

        if evt.get("_fm_progress"):
            await self._send_reply_chunks(mtype, target_id, [task_progress(self.react.store, conv_key, uid, is_owner)])
            return

        if evt.get("_fm_task_halt"):
            result = halt_task(self.react.store, conv_key, uid, is_owner, evt["_fm_task_halt"],
                               str(evt.get("_fm_reply_id") or ""))
            await self._send_reply_chunks(mtype, target_id, [result])
            return

        if evt.get("_fm_admin_command"):
            async def send(message):
                await self._send_reply_chunks(mtype, target_id, [message])

            async def recall(message_id):
                if not re.fullmatch(r"-?[0-9]+", message_id):
                    return False
                result = await self.send_action("delete_msg", {"message_id": int(message_id)})
                return result.get("status") == "ok"

            await dispatch_chat_command(evt["_fm_admin_command"], store=self.react.store, cfg=self.cfg, room=conv_key,
                                        chat=chat_id, is_owner=is_owner, group=mtype == "group", send=send, recall=recall)
            return

        if evt.get("_fm_repeat_candidate"):
            repeated = await asyncio.to_thread(repeat_text, self.cfg, self.react.store, conv_key, gid, uid, text)
            if repeated:
                await self._send_reply_chunks(mtype, target_id, [repeated])
                return
            if self.react.store.get_kv(f"agent:{conv_key}", "1") == "0" or not await asyncio.to_thread(self._group_gate_pass, text, gid):
                return

        like_target = evt.get("_fm_like_target")
        if like_target and uid:
            import time as _t
            tm = _t.gmtime(_t.time() + 8 * 3600)
            today_k = f"{tm.tm_year:04d}-{tm.tm_mon:02d}-{tm.tm_mday:02d}"
            seen = self._daily_liked.setdefault(today_k, set())
            for old_k in [k for k in list(self._daily_liked) if k != today_k]:
                self._daily_liked.pop(old_k, None)
            explicit = bool(evt.get("_fm_addressed"))
            owner_self_like = is_owner and like_target == uid
            known_name = ("Fix哥" if owner_self_like else sender_nick) if like_target == uid else ""
            if like_target in seen:
                _log_like_skip(gid, uid, like_target, "already_liked_today")
                if explicit:
                    who_label = await self._like_target_label(gid, like_target, known_name)
                    await self._send_reply_chunks(mtype, target_id, [f"今天已经帮 {who_label} 点满名片赞上限啦，明天再来找我～"])
                return
            if like_target in self._liking:
                _log_like_skip(gid, uid, like_target, "request_in_progress")
                return
            self._liking.add(like_target)
            try:
                res_like = await asyncio.to_thread(
                    self.react.tools.execute,
                    "qq_like_max",
                    {"user_id": like_target},
                    {"is_owner": is_owner, "conv_key": conv_key, "chat_kind": chat_kind, "chat_id": chat_id, "sender_id": uid, "source": "qq"},
                )
            finally:
                self._liking.discard(like_target)
            liked_n = int(res_like.get("liked") or 0)
            note = str(res_like.get("note") or "")
            if liked_n == 0:
                _log_like_skip(gid, uid, like_target, "qq_like_max_returned_zero")
                if not explicit or not note:
                    return
            at_limit = "上限" in note or "过" in note
            if liked_n > 0 or at_limit:
                seen.add(like_target)
            who_label = await self._like_target_label(gid, like_target, known_name)
            if liked_n > 0:
                msg_ok = (
                    f"已经帮 {who_label} 把今天的 {liked_n} 个名片赞全点满啦～"
                    if owner_self_like
                    else f"好哒，已帮 {who_label} 把今天的 {liked_n} 个名片赞点满啦～"
                )
                await self._send_reply_chunks(mtype, target_id, [msg_ok])
            elif at_limit:
                await self._send_reply_chunks(mtype, target_id, [f"今天已经帮 {who_label} 点满名片赞上限啦，明天再来找我～"])
            else:
                await self._send_reply_chunks(mtype, target_id, [f"给 {who_label} 点名片赞失败了：{note}"])
            return

        typing_command = evt.get("_fm_typing_command")
        if typing_command is not None:
            await self._dispatch_typing_quick(typing_command, target_id, {
                "is_owner": is_owner, "conv_key": conv_key, "chat_kind": chat_kind,
                "chat_id": chat_id, "sender_id": uid, "sender_name": sender_nick, "source": "qq",
                "typing_quick": True, "message_id": str(evt.get("message_id") or ""),
            })
            return

        quick = await asyncio.to_thread(self.react.try_quick_command, text, conv_key, is_owner, chat_kind, chat_id)
        if quick is not None or (is_owner and text.startswith("/")):
            await self._send_reply_chunks(mtype, target_id, [quick or "未知快捷指令。"])
            return

        reply_id = str(evt.get("_fm_reply_id") or "")
        if not (img_urls or reply_id or evt.get("_fm_forward_id")) and (
            mtype == "private" or evt.get("_fm_addressed")
        ) and self.react.store.steer_agent(conv_key, uid, text, ""):
            return

        ingress = self.react.store.ingress
        if self._running and not evt.get("_fm_reply_id"):
            merged = await ingress.merge(conv_key, uid, text, list(img_urls or []))
            if merged is None:
                return
            text, img_urls = merged
        img_urls = ingress.images(conv_key, uid, img_urls or [], followup=bool(evt.get("_fm_followup")))

        all_imgs = list(img_urls or [])
        if reply_id:
            q_ctx, q_imgs = await self._fetch_quoted_context(reply_id)
            if q_ctx:
                text = f"{q_ctx}\n{text}".strip()
            for qu in q_imgs:
                if qu not in all_imgs and len(all_imgs) < 4:
                    all_imgs.append(qu)
        fwd_id = str(evt.get("_fm_forward_id") or "")
        if fwd_id:
            f_ctx, f_imgs = await self._fetch_forward_summary(fwd_id)
            if f_ctx:
                text = f"[转发记录内容：\n{f_ctx[:900]}]\n{text}".strip()
            for fu in f_imgs:
                if fu not in all_imgs and len(all_imgs) < 4:
                    all_imgs.append(fu)

        downloads = await asyncio.gather(
            *(asyncio.to_thread(_download_image_data_uri, url) for url in all_imgs[:4])
        )
        data_uris = [data for data in downloads if data]
        if len(data_uris) < len(downloads):
            text += f"\n[有 {len(downloads) - len(data_uris)} 张图片下载失败，无法查看这些图片。]"

        def _pre_ack(ack_txt: str) -> None:
            if self._loop and ack_txt:
                asyncio.run_coroutine_threadsafe(self._send_reply_chunks(mtype, target_id, [ack_txt]), self._loop)

        async with self.react.store.group_run(conv_key):
            with self.react.store.conversation_thread(conv_key, uid, reply_id):
                res = await asyncio.to_thread(
                    self.react.run,
                    text,
                    conv_key,
                    is_owner,
                    "qq",
                    None,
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
                    message_id=str(evt.get("message_id") or ""),
                )
                if res.get("cancelled"):
                    return
                ans = str(res.get("answer") or "").strip()
                is_hl = bool(res.get("humanlike", False))
                if ans and mtype == "group":
                    if is_hl and evt.get("_fm_addressed"):
                        self.react.store.open_followup(conv_key, uid)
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
