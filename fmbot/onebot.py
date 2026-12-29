"""Direct OneBot v11 WebSocket driver with multimodal vision, reply-trigger, poke & room_logs."""
from __future__ import annotations

import asyncio
import base64
from concurrent.futures import ThreadPoolExecutor
import json
import random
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
from .chat_commands import chat_command, dispatch_chat_command, halt_task, registered_trigger, room_online, task_halt, progress_request, task_progress
from .plugin_api import MessageEvent, PluginContext
from .plugin_context import shared_plugin_host
from .auto_collect import (auto_collect_enabled, auto_collect_global_enabled,
                           auto_collect_group_enabled, auto_collect_switch_command,
                           evaluate_image)
from .behavior_admin import behavior_block_reason
from .chat_control import decode_huma, deletion_match, fix_codes, guarded_bot, huma_annotation
from .config import BotConfig, CredentialVault, save_runtime_overrides
import threading
from .media_bridge import archive_image, read_archived_image, report_domain_event, to_cq_image, to_cq_record
from .persona import format_qq_reply
from .typing_quick import dispatch_typing_quick, is_typing_score, typing_quick_command

if TYPE_CHECKING:
    from .react import ReactEngine


def _format_onebot_msg(text: str) -> str:
    return re.sub(r"\[image\]\s*(https?://\S+|file://\S+)", r"[CQ:image,file=\1]", text or "").strip()


def _sniff_image_mime(raw: bytes, fallback: str = "image/jpeg") -> str:
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if raw.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if raw.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if raw.startswith(b"RIFF") and raw[8:12] == b"WEBP":
        return "image/webp"
    return fallback if fallback.startswith("image/") else "image/jpeg"


def _download_image_data_uri(url: str, cfg: BotConfig | None = None) -> str | None:
    u = (url or "").strip()
    if u.startswith("media:fm_archive_"):
        if cfg is None:
            return None
        raw = read_archived_image(cfg, u)
        if not raw or len(raw) > 8 * 1024 * 1024:
            return None
        return f"data:{_sniff_image_mime(raw)};base64," + base64.b64encode(raw).decode("ascii")
    if not u.startswith(("http://", "https://")):
        return None
    raw = _download_image_bytes(u, timeout_s=6.0)
    ctype = ""
    if not raw:
        try:
            req = Request(u, headers={"User-Agent": "Mozilla/5.0 FMBot/1.0"})
            with urlopen(req, timeout=8.0) as resp:
                raw = resp.read(8 * 1024 * 1024 + 1)
                ctype = resp.headers.get_content_type() or ""
        except Exception:
            return None
    if not raw or len(raw) > 8 * 1024 * 1024:
        return None
    mime = _sniff_image_mime(raw, ctype or "image/jpeg")
    return f"data:{mime};base64," + base64.b64encode(raw).decode("ascii")


def _cq_image_fields(raw: str):
    for match in re.finditer(r"\[CQ:image,([^\]]*)\]", raw):
        fields = dict(part.split("=", 1) for part in match[1].split(",") if "=" in part)
        yield {key: value.replace("&#44;", ",").replace("&#91;", "[").replace("&#93;", "]")
               .replace("&amp;", "&") for key, value in fields.items()}


def _download_image_bytes(url: str, timeout_s: float = 6.0) -> bytes:
    """Single bounded download attempt.

    QQ multimedia URLs are short-lived: a second serial attempt after a
    12s urlopen timeout only adds ~9s of curl waiting on an already-dead
    URL (observed 33s command-to-reply). One curl -4 attempt with a hard
    max-time keeps the worst case at timeout_s.
    """
    if not (url or "").startswith(("http://", "https://")):
        return b""
    try:
        result = subprocess.run(
            ["curl", "-4", "-fsSL", "--proto", "=https,http", "--proto-redir", "=https,http",
             "-A", "Mozilla/5.0 FMBot/1.0",
             "--connect-timeout", str(max(1.0, min(3.0, timeout_s))),
             "--max-time", str(timeout_s), "--max-filesize", "8388608", "--", url],
            capture_output=True, timeout=timeout_s + 2,
        )
    except (OSError, subprocess.TimeoutExpired):
        return b""
    return result.stdout if result.returncode == 0 else b""


_ARCHIVE_WORKERS = ThreadPoolExecutor(max_workers=4, thread_name_prefix="fm-image-archive")


_CQ_AT_RE = re.compile(r"\[CQ:at,qq=([^,\]]*)(?:,[^\]]*)?\]")
_QQ_ID_RE = re.compile(r"[1-9][0-9]*")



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



_CONTINUE_EXPLAIN = (
    "自动续段只认喊文的那个人发的成绩：谁喊的文，谁打完发成绩才会自动发下一段；"
    "别人打的成绩不会触发。想接着打，让喊文的人喊「FM 下」或「fm续段」，"
    "或者自己重新喊一段、自己打完发成绩就能自动续了。"
)
_CONTINUE_ASK_RE = re.compile(
    r"(?:不自动|没自动|不会自动|怎么不|为什么不|为啥不|咋不)[^，。！？!?]{0,6}(?:发(?:文|段|下一段|了|呢|吗|$)|续(?:段|发|了|呢|吗|$))"
    r"|自动(?:发|续)(?:吗|么|的吗)"
    r"|(?:不续发|没续发|不续段|没续段|不发下一段|没发下一段)"
)


def _continue_explain_request(text: str) -> bool:
    return bool(_CONTINUE_ASK_RE.search(re.sub(r"\s+", "", text or "")))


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
        self._recent_images: dict[tuple[str, str], tuple[float, list[str], str]] = {}
        # message_id / source URL -> archived media refs, filled by the
        # background archiver so 存图 can hit local media instead of
        # re-downloading a short-lived QQ URL.
        self._archived_by_message: dict[str, list[str]] = {}
        self._archived_by_url: dict[str, str] = {}
        self._event_handlers = self
        self._event_scope = nullcontext
        self.plugins = shared_plugin_host(cfg, react)

    def _plugin_event(self, evt, text, is_owner, img_urls=None, send=None):
        mtype = str(evt.get("message_type") or "private")
        uid = str(evt.get("user_id") or "")
        gid = str(evt.get("group_id") or "")
        raw = str(evt.get("raw_message") or "")
        mentions = _mentioned_qqs(evt, raw)
        sender_obj = evt.get("sender") if isinstance(evt.get("sender"), dict) else {}
        addressed = mtype == "private" or str(self.cfg.bot_qq) in mentions
        if not addressed and mtype == "group":
            clean_raw = _CQ_AT_RE.sub("", raw).strip()
            sens = self.react.store.get_hot_config().get("trigger_sensitivity", "normal")
            name_hit = bool(re.match(
                r"^(?:@?(?:fm(?:bot)?))(?:$|[\s,:，：?!？！~～\[]|[^\x00-\x7f])",
                clean_raw, flags=re.IGNORECASE))
            if sens == "high":
                name_hit = name_hit or bool(re.search(
                    r"(?<![A-Za-z0-9_])@?fm(?:bot)?(?![A-Za-z0-9_])", clean_raw, flags=re.IGNORECASE))
            elif sens == "low":
                name_hit = False
            addressed = bool(
                name_hit
                or registered_trigger(self.react.store, f"qq_group_{gid}", text) is not None
                or self.react.store.is_bot_reply(f"qq_group_{gid}", str(evt.get("_fm_reply_id") or "")))
        event = MessageEvent(
            text=text,
            room=f"qq_group_{gid}" if mtype == "group" else f"qq_priv_{uid}",
            sender=uid, is_group=mtype == "group", is_owner=is_owner,
            mentioned_bot=str(self.cfg.bot_qq) in mentions,
            at_others_only=bool(mentions) and str(self.cfg.bot_qq) not in mentions,
            mentions=[qq for qq in mentions if qq != str(self.cfg.bot_qq)],
            mention_leading=bool(re.match(r"\s*\[CQ:at,", raw)),
            addressed=addressed,
            sender_name=str(sender_obj.get("card") or "").strip()
                        or str(sender_obj.get("nickname") or "").strip(),
            image_urls=list(img_urls or []),
            reply_id=str(evt.get("_fm_reply_id") or ""),
            message_id=str(evt.get("message_id") or ""), raw=evt)
        if send is not None:
            for key, fn in send.items():
                setattr(event, key, fn)
        return event

    async def send_action(self, action: str, params: dict, timeout_s: float = 15.0) -> dict:
        if self._ws is None:
            return {"status": "failed", "error": "OneBot WS not connected"}
        echo_id = f"fm_{uuid.uuid4().hex[:10]}"
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[echo_id] = fut
        try:
            payload = {"action": action, "params": params, "echo": echo_id}
            await self._ws.send(json.dumps(payload, ensure_ascii=False))
            result = await asyncio.wait_for(fut, timeout=timeout_s)
            # 私聊出站统一归档：通知主人/自我介绍/发文/戳一戳/定时等直发路径
            # 以前绕过 _send_reply_chunks 不进 room_logs，后台列表就不同步。
            if action in ("send_private_msg", "send_private_forward_msg") and isinstance(result, dict) and result.get("status") == "ok":
                try:
                    uid = str(params.get("user_id") or "")
                    room = f"qq_priv_{uid}"
                    data = result.get("data") if isinstance(result.get("data"), dict) else {}
                    mid = str(data.get("message_id") or "")
                    if uid and mid:
                        self.react.store.record_sent(room, mid)
                    texts = []
                    def _collect(v):
                        if isinstance(v, str):
                            texts.append(v)
                        elif isinstance(v, dict):
                            if v.get("type") == "text":
                                texts.append(str((v.get("data") or {}).get("text") or ""))
                            elif v.get("type") == "image":
                                texts.append("[图片]")
                            else:
                                for x in v.values(): _collect(x)
                        elif isinstance(v, list):
                            for x in v: _collect(x)
                    _collect(params.get("message") if action == "send_private_msg" else params.get("messages"))
                    txt = "\n".join(t for t in texts if t and t.strip())
                    txt = re.sub(r"\[CQ:image,[^\]]*\]", "[图片]", txt)
                    txt = re.sub(r"\[CQ:at,qq=[^\]]*\]", "", txt)
                    txt = re.sub(r"\[CQ:[^\]]*\]", "", txt).strip()
                    if uid and txt:
                        self.react.store.add_room_log(room, str(self.cfg.bot_qq or "fm"), "FM", txt, message_id=mid)
                except Exception as exc:
                    print(f"[fmbot-onebot] private out archive failed: {type(exc).__name__}", flush=True)
            return result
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
        if ptype == "request" and evt.get("request_type") in ("group", "friend"):
            return True
        if ptype == "notice" and evt.get("notice_type") in ("group_increase", "group_decrease", "friend_add", "friend_delete", "group_dismiss", "group_disband") \
                and (str(evt.get("user_id") or "") == str(self.cfg.bot_qq) or evt.get("notice_type") in ("friend_add", "friend_delete")):
            return True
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
            if gid in set(self.cfg.active_groups):
                return True
            # Group registered after startup (invite/manual fix): adopt it
            # into the in-memory whitelist without needing a restart.
            try:
                rec = json.loads(self.react.store.get_kv(f"group_registry:{gid}") or "{}")
            except Exception:
                rec = {}
            if rec.get("active"):
                self.cfg.active_groups.append(gid)
                print(f"[fmbot-onebot] group_adopted gid={gid}", flush=True)
                return True
            return False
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
        if evt.get("post_type") == "request" and evt.get("request_type") == "group":
            self._handle_group_request(evt)
            return False, "", False, []
        if evt.get("post_type") == "request" and evt.get("request_type") == "friend":
            self._handle_friend_request(evt)
            return False, "", False, []
        if evt.get("post_type") == "notice" and evt.get("notice_type") == "group_increase":
            self._handle_group_increase(evt)
            return False, "", False, []
        if evt.get("post_type") == "notice" and evt.get("notice_type") in ("group_decrease", "friend_add", "friend_delete", "group_dismiss", "group_disband"):
            self._handle_social_notice(evt)
            return False, "", False, []
        if evt.get("post_type") == "notice" and evt.get("notice_type") in ("group_recall", "friend_recall"):
            group = evt.get("notice_type") == "group_recall"
            sender = str(evt.get("user_id") or "")
            chat = str(evt.get("group_id") or "") if group else sender
            message_id = str(evt.get("message_id") or "")
            if sender and message_id:
                room = f"qq_{'group' if group else 'priv'}_{chat}"
                try:
                    rec = self.react.store.mark_room_log_recalled(message_id, room)
                except Exception:
                    rec = None
                if rec:
                    pending = [u for u in (rec.get("image_urls") or [])
                               if isinstance(u, str) and u.startswith("http")]
                    if pending:
                        _ARCHIVE_WORKERS.submit(self._archive_room_images,
                                                int(rec["id"]), pending, message_id)
                if chat in (self.cfg.active_groups if group else self.cfg.active_users):
                    self.react.store.stop_agents(room, sender=sender, message_id=message_id)
            return False, "", False, []
        if evt.get("post_type") == "message" and evt.get("message_type") == "private":
            # 私聊先归档再判是否处理：新好友未启用/被守卫时后台也要能看到记录。
            _uid0 = str(evt.get("user_id") or "")
            if _uid0 and _uid0 != str(self.cfg.bot_qq) and not evt.get("_fm_priv_archived"):
                try:
                    _clean0, _imgs0, _ = self._extract_text_and_images(evt)
                    _txt0 = (_clean0 + (" [图片]" if _imgs0 and "[图片]" not in _clean0 else "")).strip()
                    if _txt0:
                        _sender0 = evt.get("sender") if isinstance(evt.get("sender"), dict) else {}
                        _name0 = str(_sender0.get("card") or _sender0.get("nickname") or _uid0)
                        _log_id0 = self.react.store.add_room_log(
                            f"qq_priv_{_uid0}", _uid0, _name0, _txt0,
                            image_urls=_imgs0, message_id=str(evt.get("message_id") or ""))
                        evt["_fm_priv_archived"] = True
                        if _imgs0 and _log_id0:
                            _ARCHIVE_WORKERS.submit(self._archive_room_images, _log_id0, _imgs0,
                                                    str(evt.get("message_id") or ""))
                except Exception as exc:
                    print(f"[fmbot-onebot] private in archive failed: {type(exc).__name__}", flush=True)
        if evt.get("post_type") != "message" or not self.is_claimed_event(evt):
            return False, "", False, []
        uid = str(evt.get("user_id") or "")
        is_owner = uid in set(self.cfg.owner_ids)
        mtype = evt.get("message_type")
        clean_raw, img_urls, reply_id = self._extract_text_and_images(evt)
        if guarded_bot(self.react.store, uid):
            return False, "", False, []
        if behavior_block_reason(self.react.store, uid, clean_raw, is_owner=is_owner):
            # 后台黑名单/敏感词命中：静默忽略，与 guarded_bot 一致（不回复、不进模型）。
            return False, "", False, []
        if img_urls:
            room_key = f"qq_group_{evt.get('group_id') or ''}" if mtype == "group" else f"qq_priv_{uid}"
            if len(self._recent_images) > 512:
                cutoff = time.time() - 120.0
                self._recent_images = {k: v for k, v in self._recent_images.items() if v[0] >= cutoff}
            self._recent_images[(room_key, uid)] = (time.time(), list(img_urls), str(evt.get("message_id") or ""))
        if mtype == "group" and evt.get("message_id") and deletion_match(self.cfg, clean_raw):
            evt["_fm_delete_inbound"] = True
            return True, clean_raw, is_owner, []
        if reply_id:
            evt["_fm_reply_id"] = reply_id
        gid = str(evt.get("group_id") or "")
        online = mtype != "group" or room_online(self.react.store, f"qq_group_{gid}")
        if (mtype == "group" and gid) or (mtype == "private" and not evt.get("_fm_priv_archived")):
            fwd_id0 = str(evt.get("_fm_forward_id") or "")
            log_txt = clean_raw
            if fwd_id0 and "[转发消息]" not in log_txt:
                log_txt = (log_txt + " [转发消息]").strip()
            if img_urls and "[图片]" not in log_txt:
                log_txt = (log_txt + " [图片]").strip()
            log_txt = log_txt.strip()
            if log_txt:
                sender = evt.get("sender") if isinstance(evt.get("sender"), dict) else {}
                sender_name = str(sender.get("card") or sender.get("nickname") or uid)
                _log_room = f"qq_group_{gid}" if mtype == "group" else f"qq_priv_{uid}"
                log_id = self.react.store.add_room_log(_log_room, uid, sender_name, log_txt, image_urls=img_urls, message_id=str(evt.get("message_id") or ""))
                if fwd_id0 and log_id and self._loop is not None:
                    asyncio.run_coroutine_threadsafe(
                        self._archive_forward_log(log_id, fwd_id0, clean_raw, str(evt.get("message_id") or "")),
                        self._loop,
                    )
                if img_urls and log_id:
                    # 自动收集好图：仅已启用群、非 @别人、非机器人自己发的图；
                    # 静默登记不发消息，开关/质量/限额在归档后判定。
                    _mentions0 = _mentioned_qqs(evt, clean_raw)
                    _collect = (
                        mtype == "group" and gid in self.cfg.active_groups
                        and uid != str(self.cfg.bot_qq)
                        and not (bool(_mentions0) and str(self.cfg.bot_qq) not in _mentions0)
                    )
                    _ARCHIVE_WORKERS.submit(
                        self._archive_room_images, log_id, img_urls,
                        str(evt.get("message_id") or ""),
                        room=_log_room if _collect else "",
                        sender_id=uid if _collect else "",
                        text_hint=clean_raw if _collect else "")
                if mtype == "group" and gid and uid != str(self.cfg.bot_qq) and self.matrix is not None:
                    # 自有桥：房间在自有 homeserver 上=无外部傀儡桥（如 FM测试群），
                    # QQ 消息由 FM 中继进 MX；魔然房间在 matrix.org 有平台桥，不重复转发。
                    _hs_host = (self.cfg.matrix_homeserver or "").split("://")[-1].split("/")[0]
                    _self_rooms = [r for r, g in (self.cfg.matrix_qq_bridges or {}).items()
                                   if str(g).strip() == gid and _hs_host and r.endswith(":" + _hs_host)]
                    if _self_rooms and not clean_raw.startswith("😼 Fixmood："):
                        for _room in _self_rooms:
                            threading.Thread(
                                target=self.matrix.relay_qq_to_mx,
                                args=(_room, uid, sender_name, clean_raw, list(img_urls or []),
                                      reply_id, str(evt.get("message_id") or "")),
                                daemon=True).start()
                if mtype == "group" and (not online or not is_typing_score(clean_raw)):
                    threading.Thread(
                        target=report_domain_event,
                        args=(self.cfg, "qq", gid, uid, sender_name, log_txt, str(evt.get("message_id") or "")),
                        daemon=True,
                    ).start()
        command_text = _CQ_AT_RE.sub("", clean_raw).strip()
        _mentions = _mentioned_qqs(evt, clean_raw)
        _at_others_only = bool(_mentions) and str(self.cfg.bot_qq) not in _mentions
        if is_owner and online and not _at_others_only and (
            (mtype == "group" and gid in self.cfg.active_groups) or mtype == "private"
        ) and re.search(r"codex", command_text, re.IGNORECASE) and re.search(
            r"额度|用量|限额|配额|余额|还剩|重置|quota", command_text, re.IGNORECASE
        ) and not re.search(
            r"全部|所有|各家|各平台|deepseek|tavily|weilai|botcf|深度求索", command_text, re.IGNORECASE
        ):
            evt["_fm_codex_quota"] = True
            return True, command_text, is_owner, []
        if is_owner and mtype == "private" and command_text in ("同意", "批准", "拒绝", "不同意"):
            try:
                _pend = [e for e in self.react.store.list_social_events("pending", 20)
                         if e.get("kind") in ("group_invite", "friend_request") and not e.get("simulated")]
            except Exception:
                _pend = []
            if _pend:
                evt["_fm_social_decide"] = command_text in ("同意", "批准")
                return True, command_text, is_owner, []
        command = None if _at_others_only else chat_command(command_text)
        if command is not None:
            evt["_fm_admin_command"] = command
            return True, command_text, is_owner, []
        routed = self.plugins.route(
            self._plugin_event(evt, command_text, is_owner, img_urls), stage="early")
        if routed is not None:
            plugin_id, result = routed
            if result.action == "ignore":
                return False, "", False, []
            evt["_fm_plugin"] = (plugin_id, result.payload)
            return True, command_text, is_owner, img_urls
        auto_switch = None if _at_others_only else auto_collect_switch_command(command_text)
        if auto_switch is not None:
            evt["_fm_auto_collect_switch"] = auto_switch
            return True, command_text, is_owner, []
        if not _at_others_only and progress_request(command_text):
            evt["_fm_progress"] = True
            return True, command_text, is_owner, []
        if is_owner and not _at_others_only and command_text == "/stop":
            return True, command_text, is_owner, []
        if not online:
            return False, "", False, []
        routed = self.plugins.route(
            self._plugin_event(evt, command_text, is_owner, img_urls), stage="late")
        if routed is not None:
            plugin_id, result = routed
            if result.action == "ignore":
                # 本群该功能已关闭：完全让给别人，不响应、不进模型。
                return False, "", False, []
            evt["_fm_plugin"] = (plugin_id, result.payload)
            return True, command_text, is_owner, img_urls
        if command_text == "fix" and not _at_others_only:
            evt["_fm_huma_annotate"] = True
            return True, command_text, is_owner, []
        codes = None if _at_others_only else fix_codes(command_text)
        if codes is not None:
            evt["_fm_huma_codes"] = codes
            return True, command_text, is_owner, []
        if mtype == "group":
            room = f"qq_group_{gid}"
            mentions = _mentioned_qqs(evt, clean_raw)
            trigger = registered_trigger(self.react.store, room, command_text)
            _sens = self.react.store.get_hot_config().get("trigger_sensitivity", "normal")
            _name_hit = bool(re.match(r"^(?:@?(?:fm(?:bot)?))(?:$|[\s,:，：?!？！~～\[]|[^\x00-\x7f])", clean_raw, flags=re.IGNORECASE))
            if _sens == "high":
                _name_hit = _name_hit or bool(re.search(r"(?<![A-Za-z0-9_])@?fm(?:bot)?(?![A-Za-z0-9_])", clean_raw, flags=re.IGNORECASE))
            elif _sens == "low":
                _name_hit = False
            addressed = (
                trigger is not None or str(self.cfg.bot_qq) in mentions
                or _name_hit
                or self.react.store.is_bot_reply(f"qq_group_{gid}", reply_id)
            )
            cleaned = _CQ_AT_RE.sub("", clean_raw).strip()
            if re.match(r"^(?:@?(?:fm(?:bot)?))(?:$|[\s,:，：?!？！~～\[]|[^\x00-\x7f])", cleaned, flags=re.IGNORECASE):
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
            evt["_fm_mention_targets"] = [qq for qq in targets if _QQ_ID_RE.fullmatch(qq)]
            if addressed or not mentions or is_typing_score(clean_raw):
                if addressed and len(targets) > 1 and "成绩曲线" in cleaned:
                    typing_command = {"error": "一次只能查一个人的成绩曲线。"}
                else:
                    typing_command = typing_quick_command(
                        cleaned, addressed=addressed,
                        mention_user_id=targets[0] if len(targets) == 1 and _QQ_ID_RE.fullmatch(targets[0]) else "",
                    )
                if typing_command is None and _continue_explain_request(cleaned):
                    typing_command = {"action": "library_continue_explain"}
                if typing_command is None and addressed and re.sub(r"\s+", "", cleaned) in ("下", "下段", "下一段"):
                    typing_command = {"action": "library_continue_same"}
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
                elif not cleaned and (reply_id or evt.get("_fm_forward_id")):
                    cleaned = "请看一下我引用的这条消息"
                return bool(cleaned), cleaned, is_owner, img_urls
            if cleaned and not mentions and not img_urls and not reply_id and clean_raw == cleaned:
                routed = self.plugins.route(
                    self._plugin_event(evt, cleaned, is_owner), stage="observe")
                if routed is not None and routed[1].action == "handled":
                    evt["_fm_plugin"] = (routed[0], {**(routed[1].payload or {}), "stage": "observe"})
                    return True, cleaned, is_owner, []
            if agent_enabled and cleaned and self._group_gate_pass(cleaned, gid=gid):
                return True, cleaned, is_owner, img_urls
            return False, "", False, []

        if mtype == "private":
            halt = task_halt(re.sub(r"^@?fm(?:bot)?[,，:：\s]*", "", command_text, flags=re.IGNORECASE))
            if halt:
                evt["_fm_task_halt"] = halt
                return True, command_text, is_owner, []
            typing_command = typing_quick_command(command_text, addressed=True)
            if typing_command is None and _continue_explain_request(command_text):
                typing_command = {"action": "library_continue_explain"}
            if typing_command is None and re.sub(r"\s+", "", re.sub(r"^@?fm(?:bot)?[,，:：]*", "", command_text, flags=re.IGNORECASE)) in ("下", "下段", "下一段"):
                typing_command = {"action": "library_continue_same"}
            if typing_command is not None:
                evt["_fm_typing_command"] = typing_command
                return True, command_text, is_owner, []
        text_out = clean_raw.strip() or ("请看一下图片内容" if img_urls else "")
        return bool(text_out), text_out, is_owner, img_urls


    def _register_group(self, gid: str, *, source: str, name: str = "", active: bool = True) -> bool:
        """Register a joined group: persist registry (backend-visible) and, when
        active, add to the speaking whitelist in memory + runtime config."""
        gid = str(gid or "").strip()
        if not gid.isdigit():
            return False
        store = self.react.store
        key = f"group_registry:{gid}"
        try:
            prev = json.loads(store.get_kv(key) or "{}")
        except Exception:
            prev = {}
        record = {
            "group_id": gid,
            "name": name or str(prev.get("name") or ""),
            "source": source,
            "active": bool(active),
            "registered_at": prev.get("registered_at") or time.time(),
            "updated_at": time.time(),
        }
        store.set_kv(key, json.dumps(record, ensure_ascii=False))
        if active and gid not in self.cfg.active_groups:
            self.cfg.active_groups.append(gid)
            try:
                save_runtime_overrides({"active_groups": list(self.cfg.active_groups)})
            except Exception as exc:
                print(f"[fmbot-onebot] persist active_groups failed: {exc}", flush=True)
        print(f"[fmbot-onebot] group_registered gid={gid} source={source} active={active}", flush=True)
        return True


    def _domain_post(self, path: str, payload: dict) -> dict:
        try:
            req = Request(self.cfg.domain_url.rstrip("/") + path,
                          data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                          headers={"Content-Type": "application/json"}, method="POST")
            with urlopen(req, timeout=4.0) as resp:
                return json.loads(resp.read().decode("utf-8", errors="ignore") or "{}")
        except Exception as exc:
            print(f"[fmbot-onebot] domain_post {path} failed: {exc}", flush=True)
            return {}

    def _enable_group_all(self, gid: str) -> None:
        """New/manually-added group: every per-group capability on except humanlike (opt-in only, never default)."""
        gid = str(gid); room = f"qq_group_{gid}"; store = self.react.store
        for key in (f"online:{room}", f"agent:{room}", f"repeat:{room}",
                    f"saved_image:{room}", f"auto_collect:{room}"):
            store.set_kv(key, "1")
        caps = ("agent", "library", "contest", "ai_contest", "scores", "recall",
                "repeat", "poke", "score_archive")
        for cap in caps:
            store.set_kv(f"capability:{room}:{cap}", "1")
        self._domain_post("/group-state", {"group_id": gid, "online": True})
        self._domain_post("/repeat-follow/state", {"group_id": gid, "enabled": True})
        for cap in caps:
            self._domain_post("/group-capability", {"group_id": gid, "capability": cap, "enabled": True})

    def _enable_friend_all(self, uid: str) -> None:
        """New/manually-added friend: all capabilities on except humanlike (opt-in only)."""
        uid = str(uid); room = f"qq_priv_{uid}"; store = self.react.store
        for key in (f"online:{room}", f"agent:{room}", f"saved_image:{room}"):
            store.set_kv(key, "1")
        if uid not in self.cfg.active_users:
            self.cfg.active_users.append(uid)
            try:
                save_runtime_overrides({"active_users": list(self.cfg.active_users)})
            except Exception as exc:
                print(f"[fmbot-onebot] persist active_users failed: {exc}", flush=True)

    def _send_intro_once(self, kind: str, target: str) -> bool:
        key = f"intro_sent:{kind}:{target}"
        if self.react.store.get_kv(key):
            return False
        if kind == "group":
            res = self.send_action_sync("send_group_msg", {"group_id": int(target),
                "message": "大家好，我是 FM。@我 就能聊天，也能发文、存图、点赞，群里有事喊我就行。"}, timeout_s=10.0)
        else:
            res = self.send_action_sync("send_private_msg", {"user_id": int(target),
                "message": "你好，我是 FM。以后想聊天、查东西、发文存图，直接私聊我就行。"}, timeout_s=10.0)
        ok = isinstance(res, dict) and res.get("status") == "ok"
        if ok:
            self.react.store.set_kv(key, str(time.time()))
        print(f"[fmbot-onebot] intro {kind} {target} ok={ok}", flush=True)
        return ok

    def _group_display_name(self, gid: str) -> str:
        try:
            res = self.send_action_sync("get_group_info", {"group_id": int(gid)}, timeout_s=5.0)
            data = res.get("data") if isinstance(res, dict) else None
            if isinstance(data, dict):
                return str(data.get("group_name") or "")
        except Exception:
            pass
        return ""

    def _handle_group_request(self, evt: dict) -> None:
        """OneBot request event: someone invites FM into a group (sub_type=invite)
        or asks to join a group FM admins (sub_type=add, ignored)."""
        if evt.get("sub_type") != "invite":
            return
        gid = str(evt.get("group_id") or "")
        uid = str(evt.get("user_id") or "")
        flag = str(evt.get("flag") or "")
        if not gid or not flag:
            return
        if uid in set(self.cfg.owner_ids):
            res = self.send_action_sync(
                "set_group_add_request",
                {"flag": flag, "sub_type": "invite", "approve": True},
                timeout_s=10.0,
            )
            ok = isinstance(res, dict) and res.get("status") == "ok"
            self._social("group_invite", status="approved" if ok else "pending", user_id=uid, group_id=gid,
                         flag=flag, sub_type="invite", source="owner_invite", detail="主人邀请自动同意" if ok else f"主人邀请同意失败：{res}")
            print(f"[fmbot-onebot] group_invite owner gid={gid} approved={ok}", flush=True)
            if ok:
                name = self._group_display_name(gid)
                self._register_group(gid, source="owner_invite", name=name, active=True)
                self._enable_group_all(gid); self._send_intro_once("group", gid)
                self.notify_owner(f"已同意加入群「{name or gid}」（{gid}），新群已启用，可以直接 @我 说话。")
            else:
                self.notify_owner(f"同意加入群 {gid} 失败：{res}，麻烦手动处理一下。")
        else:
            # Stranger invite: do not auto-approve; record pending and tell owner.
            self.react.store.set_kv(
                f"pending_group_invite:{gid}",
                json.dumps({"group_id": gid, "inviter": uid, "flag": flag, "ts": time.time()},
                           ensure_ascii=False),
            )
            self._social("group_invite", status="pending", user_id=uid, group_id=gid, flag=flag,
                         sub_type="invite", source="stranger_invite", detail="陌生人邀请入群，后台待审批可批准或拒绝")
            print(f"[fmbot-onebot] group_invite stranger gid={gid} inviter={uid} pending", flush=True)
            self.notify_owner(f"有人邀请我加入群 {gid}（邀请人 {uid}），不是主人邀请，我先没同意。回复「同意」我就进群，回复「拒绝」就不进；后台也能处理。")

    def _handle_group_increase(self, evt: dict) -> None:
        """FM itself joined a group (invite card accepted, manual join, ...)."""
        if str(evt.get("user_id") or "") != str(self.cfg.bot_qq):
            return
        gid = str(evt.get("group_id") or "")
        operator = str(evt.get("operator_id") or "")
        if not gid:
            return
        name = self._group_display_name(gid)
        self._register_group(gid, source="group_increase", name=name, active=True)
        self._enable_group_all(gid)
        if not self._social_recent("group_joined", group_id=gid):
            self._social("group_joined", status="info", group_id=gid, group_name=name, user_id=operator, source="group_increase", detail="已加入，全部能力已开启（拟人除外）")
        self._send_intro_once("group", gid)
        self.notify_owner(f"我已加入群「{name or gid}」（{gid}），全部能力已开启（拟人除外）并已自我介绍。")


    def _social(self, kind: str, **kw) -> dict:
        try:
            return self.react.store.add_social_event(kind, **kw)
        except Exception as exc:
            print(f"[fmbot-onebot] social record failed {kind}: {exc}", flush=True)
            return {}
    def _social_recent(self, kind: str, group_id: str = "", user_id: str = "", within: float = 3600) -> bool:
        try:
            for e in self.react.store.list_social_events("", 50):
                if e.get("kind") == kind and str(e.get("group_id") or "") == str(group_id) and str(e.get("user_id") or "") == str(user_id) and time.time() - float(e.get("created_at") or 0) < within:
                    return True
        except Exception:
            pass
        return False
    def _handle_friend_request(self, evt: dict) -> None:
        uid = str(evt.get("user_id") or ""); flag = str(evt.get("flag") or "")
        comment = str(evt.get("comment") or "")[:200]
        if not uid or not flag:
            return
        if uid in set(self.cfg.owner_ids):
            res = self.send_action_sync("set_friend_add_request", {"flag": flag, "approve": True}, timeout_s=10.0)
            ok = isinstance(res, dict) and res.get("status") == "ok"
            self._social("friend_request", status="approved" if ok else "pending", user_id=uid,
                         flag=flag, source="owner_auto", detail=f"主人好友申请自动{'同意' if ok else '同意失败：'+str(res)} {comment}")
            if ok:
                self.react.store.set_kv(f"friend_registry:{uid}", json.dumps({"user_id": uid, "nickname": "", "source": "owner_friend", "updated_at": time.time()}, ensure_ascii=False))
                self.notify_owner(f"已自动同意你的好友申请（{uid}）。")
            else:
                self.notify_owner(f"同意好友申请 {uid} 失败：{res}，已登记待审，后台可处理。")
        else:
            self._social("friend_request", status="pending", user_id=uid, flag=flag, source="stranger",
                         detail=f"陌生人好友申请{('：'+comment) if comment else ''}，后台「技能与盯梢/概览待审批」可批准或拒绝")
            print(f"[fmbot-onebot] friend_request stranger uid={uid} pending", flush=True)
            self.notify_owner(f"有人加我好友（{uid}{('，留言：'+comment) if comment else ''}），我先没同意。回复「同意」我就加，回复「拒绝」就不加；后台也能处理。")
    def _handle_social_notice(self, evt: dict) -> None:
        nt = str(evt.get("notice_type") or ""); sub = str(evt.get("sub_type") or "")
        gid = str(evt.get("group_id") or ""); uid = str(evt.get("user_id") or "")
        operator = str(evt.get("operator_id") or "")
        bot = str(self.cfg.bot_qq)
        if nt == "friend_add":
            self.react.store.set_kv(f"friend_registry:{uid}", json.dumps({"user_id": uid, "nickname": "", "source": "friend_add", "updated_at": time.time()}, ensure_ascii=False))
            self._enable_friend_all(uid)
            if not self._social_recent("friend_added", user_id=uid):
                self._social("friend_added", status="info", user_id=uid, source="notice", detail="已成为好友，全部能力已开启（拟人除外）")
            self._send_intro_once("friend", uid)
            return
        if nt == "friend_delete":
            if not self._social_recent("friend_deleted", user_id=uid):
                self._social("friend_deleted", status="info", user_id=uid, source="notice", detail="好友已被删除（对方删除或被移除）")
                self.react.store.delete_kv(f"friend_registry:{uid}")
                self.notify_owner(f"好友 {uid} 已不在好友列表（被删或移除），已登记后台。")
            return
        if nt in ("group_dismiss", "group_disband"):
            if not self._social_recent("group_dismissed", group_id=gid):
                name = ""
                try: name = str(json.loads(self.react.store.get_kv(f"group_registry:{gid}") or "{}").get("name") or "")
                except Exception: pass
                self._social("group_dismissed", status="info", group_id=gid, group_name=name, user_id=operator, source="notice", detail="群已解散")
                if gid in self.cfg.active_groups:
                    self.cfg.active_groups.remove(gid)
                    try: save_runtime_overrides({"active_groups": list(self.cfg.active_groups)})
                    except Exception: pass
                self.notify_owner(f"群「{name or gid}」（{gid}）已解散，已登记后台并移出启用名单。")
            return
        if nt == "group_decrease" and uid == bot:
            kind = "group_kicked" if sub in ("kick", "kick_me") else "group_left"
            if self._social_recent(kind, group_id=gid):
                return
            name = ""
            try: name = str(json.loads(self.react.store.get_kv(f"group_registry:{gid}") or "{}").get("name") or "")
            except Exception: pass
            detail = f"被移出群（操作人 {operator}）" if kind == "group_kicked" else "已退出群"
            self._social(kind, status="info", group_id=gid, group_name=name, user_id=operator, sub_type=sub, source="notice", detail=detail)
            # mark registry inactive, keep history
            try:
                prev = json.loads(self.react.store.get_kv(f"group_registry:{gid}") or "{}")
                prev.update({"active": False, "left_at": time.time(), "updated_at": time.time()})
                self.react.store.set_kv(f"group_registry:{gid}", json.dumps(prev, ensure_ascii=False))
            except Exception:
                pass
            if gid in self.cfg.active_groups:
                self.cfg.active_groups.remove(gid)
                try: save_runtime_overrides({"active_groups": list(self.cfg.active_groups)})
                except Exception: pass
            self.notify_owner(f"我{detail}「{name or gid}」（{gid}），已登记后台，不再在该群发言。")

    async def _handle_poke(self, evt: dict) -> None:
        if not self.is_claimed_event(evt):
            return
        uid = str(evt.get("user_id") or "")
        gid = str(evt.get("group_id") or "")
        if not uid or uid == str(self.cfg.bot_qq):
            return
        if guarded_bot(self.react.store, uid):
            return
        if behavior_block_reason(self.react.store, uid, "", is_owner=uid in set(self.cfg.owner_ids)):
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


    async def _sync_loop(self) -> None:
        """Reconcile every 5min: manually added groups/friends (no request
        event, or approved in QQ itself) are registered, fully enabled,
        pending social events cleared, and intro sent once. First run is a
        baseline: existing stock gets all capabilities on without intro
        spam, except inactive/pending ones which count as manual adds."""
        await asyncio.sleep(3)
        while self._running and self._ws is not None:
            try:
                store = self.react.store
                baseline = not store.get_kv("sync:manual_baseline_v1")
                pending = [e for e in store.list_social_events("pending", 50) if not e.get("simulated")]
                result = {"ok": True, "groups_seen": 0, "groups_registered": 0, "groups_renamed": 0,
                          "friends_seen": 0, "friends_registered": 0, "new_enabled": 0,
                          "pending_cleared": 0, "intros_sent": 0, "baseline": baseline,
                          "errors": [], "at": time.time(), "source": "onebot_loop"}
                def clear_pending(kind, group_id="", user_id=""):
                    n = 0
                    for e in pending:
                        if e.get("kind") != kind:
                            continue
                        if group_id and str(e.get("group_id") or "") != group_id:
                            continue
                        if user_id and str(e.get("user_id") or "") != user_id:
                            continue
                        store.decide_social_event(e["id"], "approved", decided_by="manual_sync")
                        n += 1
                    return n
                gr = await self.send_action("get_group_list", {}, timeout_s=15.0)
                glist = gr.get("data") if isinstance(gr, dict) else None
                groups_ok = isinstance(glist, list)
                if groups_ok:
                    result["groups_seen"] = len(glist)
                    for g in glist:
                        if not isinstance(g, dict):
                            continue
                        gid = str(g.get("group_id") or ""); gname = str(g.get("group_name") or "")
                        if not gid.isdigit():
                            continue
                        try:
                            prev = json.loads(store.get_kv(f"group_registry:{gid}") or "{}")
                        except Exception:
                            prev = {}
                        is_new = not prev
                        was_inactive = bool(prev) and not prev.get("active") and gid not in self.cfg.active_groups
                        pend = any(e.get("kind") in ("group_invite", "group_joined_inactive")
                                   and str(e.get("group_id") or "") == gid for e in pending)
                        if is_new:
                            result["groups_registered"] += 1
                        elif gname and prev.get("name") != gname:
                            result["groups_renamed"] += 1
                        store.set_kv(f"group_registry:{gid}", json.dumps(
                            {"group_id": gid, "name": gname or prev.get("name") or "",
                             "source": prev.get("source") or "sync_reconcile", "active": True,
                             "member_count": g.get("member_count"),
                             "registered_at": prev.get("registered_at") or time.time(), "updated_at": time.time()},
                            ensure_ascii=False))
                        if gid not in self.cfg.active_groups:
                            self.cfg.active_groups.append(gid)
                            try:
                                save_runtime_overrides({"active_groups": list(self.cfg.active_groups)})
                            except Exception:
                                pass
                        manual = is_new or was_inactive or pend
                        if baseline and not manual:
                            await asyncio.to_thread(self._enable_group_all, gid)
                            if not store.get_kv(f"intro_sent:group:{gid}"):
                                store.set_kv(f"intro_sent:group:{gid}", f"baseline:{time.time()}")
                        elif manual:
                            await asyncio.to_thread(self._enable_group_all, gid)
                            result["new_enabled"] += 1
                            result["pending_cleared"] += clear_pending("group_invite", group_id=gid)
                            result["pending_cleared"] += clear_pending("group_joined_inactive", group_id=gid)
                            if await asyncio.to_thread(self._send_intro_once, "group", gid):
                                result["intros_sent"] += 1
                            self.notify_owner(f"已同步新群「{gname or gid}」（{gid}）：全部能力开启（拟人除外），后台已更新。")
                else:
                    result["errors"].append(f"get_group_list: {str(gr)[:200]}")
                fr = await self.send_action("get_friend_list", {}, timeout_s=15.0)
                flist = fr.get("data") if isinstance(fr, dict) else None
                friends_ok = isinstance(flist, list)
                if friends_ok:
                    result["friends_seen"] = len(flist)
                    for f in flist:
                        if not isinstance(f, dict):
                            continue
                        uid = str(f.get("user_id") or "")
                        if not uid.isdigit() or uid == str(self.cfg.bot_qq):
                            continue
                        prev_raw = store.get_kv(f"friend_registry:{uid}")
                        is_new = not prev_raw
                        pend = any(e.get("kind") == "friend_request"
                                   and str(e.get("user_id") or "") == uid for e in pending)
                        if is_new:
                            result["friends_registered"] += 1
                        store.set_kv(f"friend_registry:{uid}", json.dumps(
                            {"user_id": uid, "nickname": str(f.get("nickname") or ""),
                             "remark": str(f.get("remark") or ""), "source": "sync_reconcile", "updated_at": time.time()},
                            ensure_ascii=False))
                        manual = is_new or pend
                        if baseline and not manual:
                            await asyncio.to_thread(self._enable_friend_all, uid)
                            if not store.get_kv(f"intro_sent:friend:{uid}"):
                                store.set_kv(f"intro_sent:friend:{uid}", f"baseline:{time.time()}")
                        elif manual:
                            await asyncio.to_thread(self._enable_friend_all, uid)
                            result["new_enabled"] += 1
                            result["pending_cleared"] += clear_pending("friend_request", user_id=uid)
                            if await asyncio.to_thread(self._send_intro_once, "friend", uid):
                                result["intros_sent"] += 1
                            self.notify_owner(f"已同步新好友 {f.get('nickname') or uid}（{uid}）：全部能力开启（拟人除外），后台已更新。")
                else:
                    result["errors"].append(f"get_friend_list: {str(fr)[:200]}")
                if baseline and groups_ok and friends_ok:
                    store.set_kv("sync:manual_baseline_v1", str(time.time()))
                result["ok"] = not result["errors"]
                store.set_kv("sync:last_reconcile", json.dumps(result, ensure_ascii=False))
                print(f"[fmbot-onebot] sync_reconcile groups={result['groups_seen']} friends={result['friends_seen']} new_enabled={result['new_enabled']} pending_cleared={result['pending_cleared']} intros={result['intros_sent']} baseline={baseline} errors={result['errors']}", flush=True)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                print(f"[fmbot-onebot] sync_reconcile failed: {exc}", flush=True)
            await asyncio.sleep(300)

    async def run_forever(self) -> None:
        if not self.cfg.onebot_enabled:
            return
        self._running = True
        self._loop = asyncio.get_running_loop()
        asyncio.create_task(self._run_split_proxy())
        headers = {"Authorization": f"Bearer {self.vault.onebot_token}"} if self.vault.onebot_token else {}
        reconnect_delay = 2.0
        while self._running:
            try:
                async with websockets.connect(
                    self.cfg.onebot_ws_url,
                    additional_headers=headers,
                    ping_interval=20,
                    max_size=64 * 1024 * 1024,
                ) as ws:
                    self._ws = ws
                    reconnect_delay = 2.0
                    print(f"[fmbot-onebot] connected to {self.cfg.onebot_ws_url}", flush=True)
                    queues = [asyncio.Queue(maxsize=128) for _ in range(4)]
                    workers = [asyncio.create_task(self._receive_events(queue)) for queue in queues]
                    sync_task = asyncio.create_task(self._sync_loop())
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
                        sync_task.cancel()
                        for worker in workers:
                            worker.cancel()
                        await asyncio.gather(sync_task, *workers, return_exceptions=True)
            except Exception as exc:
                self._ws = None
                # Exponential backoff (2s -> 60s cap): a dead OneBot used
                # to produce 1344 fixed-interval reconnects at boot.
                print(f"[fmbot-onebot] reconnect in {reconnect_delay:.0f}s ({exc})", flush=True)
                await asyncio.sleep(reconnect_delay)
                reconnect_delay = min(60.0, reconnect_delay * 2)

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

    def _archive_private_reply(self, room: str, chunks: list[str], message_id: str = "") -> None:
        # 私聊 FM 回复归档（群聊主回复已在 dispatch 处归档，避免重复只归私聊）
        try:
            txt = "\n".join(str(c or "") for c in chunks)
            txt = re.sub(r"\[CQ:image,[^\]]*\]", "[图片]", txt)
            txt = re.sub(r"\[CQ:[^\]]*\]", "", txt).strip()
            if txt:
                self.react.store.add_room_log(room, str(self.cfg.bot_qq or "fm"), "FM", txt,
                                              message_id=str(message_id or ""))
        except Exception as exc:
            print(f"[fmbot-onebot] private reply archive failed: {type(exc).__name__}", flush=True)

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
        for nd in nodes[:12]:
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
                lines.append(f"{who}: {ntxt[:260]}")
            elif nimgs:
                lines.append(f"{who}: [图片]")
        return "\n".join(lines), imgs

    async def _archive_forward_log(self, log_id: int, fwd_id: str, prefix_text: str = "", message_id: str = "") -> None:
        try:
            f_ctx, f_imgs = await self._fetch_forward_summary(fwd_id)
            if not f_ctx and not f_imgs:
                return
            summary = " | ".join(ln.strip() for ln in (f_ctx or "").splitlines() if ln.strip()) or "[图片]"
            new_txt = (((prefix_text.strip() + " ") if prefix_text.strip() else "") + "[转发消息] " + summary)[:600]
            self.react.store.update_room_log_content(log_id, new_txt, f_imgs or None)
            if f_imgs:
                _ARCHIVE_WORKERS.submit(self._archive_room_images, log_id, f_imgs, message_id)
        except Exception as exc:
            print(f"[fmbot-onebot] archive forward failed log_id={log_id}: {type(exc).__name__}", flush=True)

    def _archive_room_images(self, log_id: int, urls: list[str], message_id: str = "",
                             room: str = "", sender_id: str = "",
                             text_hint: str = "") -> None:
        archived = []
        for url in urls:
            ref = ""
            data = b""
            for attempt in range(2):
                if attempt:
                    time.sleep(0.5)
                try:
                    data = _download_image_bytes(url, timeout_s=6.0)
                    if not data and attempt == 1:
                        req = Request(url, headers={"User-Agent": "Mozilla/5.0 FMBot/1.0"})
                        with urlopen(req, timeout=8.0) as resp:
                            raw = resp.read(8 * 1024 * 1024 + 1)
                        if raw and len(raw) <= 8 * 1024 * 1024:
                            data = raw
                    ref = archive_image(self.cfg, data)
                except (OSError, ValueError, sqlite3.Error, subprocess.TimeoutExpired) as exc:
                    print(f"[fmbot-onebot] archive image failed: {type(exc).__name__}", flush=True)
                if ref:
                    break
            if ref and room:
                # 静默自动收集：不发群消息、不 @人；失败只打日志。
                try:
                    self._maybe_auto_collect(ref, data, room, sender_id,
                                             message_id, text_hint)
                except Exception as exc:
                    print(f"[fmbot-auto-collect] failed: {type(exc).__name__}", flush=True)
            if not ref:
                print(f"[fmbot-onebot] archive image unavailable log_id={log_id}", flush=True)
            else:
                if len(self._archived_by_url) > 2048:
                    self._archived_by_url.clear()
                self._archived_by_url[url] = ref
            archived.append(ref or url)
        refs = [r for r in archived if r.startswith("media:fm_archive_")]
        if message_id and refs:
            if len(self._archived_by_message) > 2048:
                self._archived_by_message.clear()
            self._archived_by_message[str(message_id)] = refs
        self.react.store.set_room_log_images(log_id, archived)

    def _maybe_auto_collect(self, ref: str, data: bytes, room: str,
                            sender_id: str, message_id: str,
                            text_hint: str = "") -> str:
        """质量达标的群图静默登记进「自动收集」；返回判定结果（测试/日志用）。"""
        store = self.react.store
        if not auto_collect_enabled(store, room):
            return "disabled"
        meta = evaluate_image(data, text_hint)
        if not meta["ok"]:
            return f"rejected:{meta['reason']}"
        sha256 = ref.removeprefix("media:fm_archive_")
        result = store.auto_collect_image(ref, sha256, room, sender_id,
                                          str(message_id or ""), meta)
        if result == "collected":
            print(f"[fmbot-auto-collect] collected room={room} "
                  f"{meta['width']}x{meta['height']} {meta['format']} "
                  f"size={meta['size']}", flush=True)
        return result

    async def _wait_archived_refs(self, message_id: str, budget_s: float = 1.2) -> list[str]:
        """Briefly wait for the background archiver to land a just-sent image."""
        deadline = time.monotonic() + budget_s
        while True:
            refs = self._archived_by_message.get(str(message_id)) or []
            if refs or time.monotonic() >= deadline:
                return list(refs)
            await asyncio.sleep(0.05)

    async def _fetch_quoted_images(self, reply_id: str) -> tuple[list[str], str, float]:
        """Images + sender + timestamp of a quoted message, short timeouts."""
        mid: int | str = int(reply_id) if reply_id.lstrip("-").isdigit() else reply_id
        resp = await self.send_action("get_msg", {"message_id": mid}, timeout_s=3.0)
        if not (isinstance(resp, dict) and resp.get("status") == "ok"):
            return [], "", 0.0
        d = resp.get("data") if isinstance(resp.get("data"), dict) else {}
        snd = d.get("sender") if isinstance(d.get("sender"), dict) else {}
        sender = str(snd.get("user_id") or d.get("user_id") or "")
        try:
            ts = float(d.get("time") or 0)
        except (TypeError, ValueError):
            ts = 0.0
        q_evt = {"message": d.get("message"), "raw_message": d.get("raw_message") or ""}
        _, urls, _ = self._extract_text_and_images(q_evt)
        message = q_evt["message"]
        if isinstance(message, list):
            attachments = [seg["data"] for seg in message if isinstance(seg, dict)
                           and seg.get("type") == "image" and isinstance(seg.get("data"), dict)]
        else:
            attachments = list(_cq_image_fields(str(q_evt["raw_message"] or message or "")))
        file_ids = []
        for attachment in attachments[:4]:
            file_id = str(attachment.get("file") or "").strip()
            url = str(attachment.get("url") or "").strip()
            if file_id and not url.startswith(("https://", "http://")):
                file_ids.append(file_id)
        if file_ids and len(urls) < 4:
            resolved = await asyncio.gather(*(
                self.send_action("get_image", {"file": fid}, timeout_s=2.0) for fid in file_ids[:4]
            ))
            for item in resolved:
                info = item.get("data") if isinstance(item, dict) else None
                if isinstance(item, dict) and item.get("status") == "ok" and isinstance(info, dict):
                    url = str(info.get("url") or "").strip()
                    if url.startswith(("https://", "http://")) and url not in urls:
                        urls.append(url)
        return urls[:4], sender, ts

    async def _fetch_quoted_context(self, reply_id: str, conv_key: str = "") -> tuple[str, list[str]]:
        if not reply_id:
            return "", []
        cached_refs = list(self._archived_by_message.get(str(reply_id)) or [])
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
        # Prefer local archived refs to avoid short-lived QQ CDN failures
        q_imgs = [self._archived_by_url.get(u, u) for u in q_imgs]
        for ref in cached_refs:
            if ref not in q_imgs:
                q_imgs.insert(0, ref)
        q_imgs = q_imgs[:4]
        if attachments and conv_key and (len(q_imgs) < min(len(attachments), 4) or any(not u.startswith("media:fm_archive_") for u in q_imgs)):
            try:
                q_ts = float(d.get("time") or 0.0)
                q_uid = str(snd.get("user_id") or "").strip()
                if q_ts > 0:
                    local_refs = self.react.store.room_log_image_refs(
                        conv_key, sender_id=q_uid, since=q_ts - 20.0, until=q_ts + 20.0
                    )
                    if local_refs:
                        merged_refs: list[str] = []
                        for r in local_refs + q_imgs:
                            if r not in merged_refs:
                                merged_refs.append(r)
                        q_imgs = merged_refs[:4]
            except Exception:
                pass
        if q_txt and q_imgs:
            ctx_line = f"[引用 {q_who} 的消息（附带 {len(q_imgs)} 张图片）：{q_txt[:800]}]"
        elif q_imgs:
            ctx_line = f"[引用 {q_who} 发送的 {len(q_imgs)} 张图片]"
        elif attachments:
            ctx_line = f"[引用 {q_who} 的消息（原图未能取回）：{q_txt[:800]}]"
        elif q_txt:
            ctx_line = f"[引用 {q_who} 的消息：{q_txt[:800]}]"
        else:
            ctx_line = ""
        return ctx_line, q_imgs

    async def _dispatch_typing_quick(self, command: dict, target_id: int, ctx: dict) -> None:
        is_group = ctx["chat_kind"] == "group"
        # @某人查官网赛事：成绩记录存官网昵称，先把群名片/昵称解出来再查；
        # 555/群赛文按 QQ 号精确查，不用名字。
        if (is_group and command.get("action") == "contest_chart_image"
                and command.get("mention_user_id")
                and str(command.get("query")) in ("HB", "100000", "99999", "100004")):
            label = await self._like_target_label(
                str(target_id), str(command["mention_user_id"]), "")
            if label and not label.startswith("QQ "):
                command = {**command, "user": label}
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

        await dispatch_typing_quick(self.react.tools, command, ctx, send, recall, forward, llm=self.react.llm)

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

    async def _collect_save_images(self, evt: dict, img_urls: list[str],
                                   conv_key: str, uid: str) -> dict:
        """插件 API 的 collect_images：已归档媒体优先（本地命中即时完成），
        其次才下载短时效 URL。返回插件约定的 items/source/failed/found。"""
        store = self.react.store
        source = "same-message"
        refs: list[str] = []
        urls = list(img_urls)
        source_message_id = str(evt.get("message_id") or "")
        reply_id = str(evt.get("_fm_reply_id") or "")
        q_sender, q_ts = "", 0.0
        recent = self._recent_images.get((conv_key, uid))
        recent_fresh = bool(recent and time.time() - recent[0] <= 120.0)
        if not urls and reply_id:
            source = "reply"
            source_message_id = reply_id
            if recent_fresh and recent[2] == reply_id:
                refs = await self._wait_archived_refs(reply_id)
            else:
                refs = list(self._archived_by_message.get(reply_id) or [])
            if not refs and recent_fresh and recent[2] == reply_id:
                refs = await asyncio.to_thread(
                    store.room_log_image_refs, conv_key, uid, recent[0] - 5, recent[0] + 5)
            if not refs:
                urls, q_sender, q_ts = await self._fetch_quoted_images(reply_id)
                if not urls and q_sender and q_ts:
                    refs = await asyncio.to_thread(
                        store.room_log_image_refs, conv_key, q_sender, q_ts - 5, q_ts + 5)
        if not urls and not refs and recent_fresh:
            source = "recent"
            _, urls, source_message_id = recent
            refs = list(self._archived_by_message.get(str(source_message_id)) or [])
            if not refs:
                refs = await asyncio.to_thread(
                    store.room_log_image_refs, conv_key, uid, recent[0] - 5, recent[0] + 5)
            if refs:
                urls = []
        found = bool(urls or refs)
        pending = []
        for url in urls[:4]:
            ref = self._archived_by_url.get(url) or ""
            if ref:
                if ref not in refs:
                    refs.append(ref)
            else:
                pending.append(url)
        failed = 0
        if pending:
            async def _fetch_and_archive(url: str) -> str:
                data = await asyncio.to_thread(_download_image_bytes, url, 4.0)
                if not data:
                    return ""
                return await asyncio.to_thread(archive_image, self.cfg, data)
            results = await asyncio.gather(*(_fetch_and_archive(u) for u in pending),
                                           return_exceptions=True)
            for url, ref in zip(pending, results):
                if isinstance(ref, str) and ref:
                    self._archived_by_url[url] = ref
                    if ref not in refs:
                        refs.append(ref)
                else:
                    failed += 1
        if not refs and q_sender and q_ts:
            refs = await asyncio.to_thread(
                store.room_log_image_refs, conv_key, q_sender, q_ts - 5, q_ts + 5)
            found = found or bool(refs)
        items = [(ref, ref.removeprefix("media:fm_archive_")) for ref in refs[:4]]
        return {"items": items, "source": source, "source_message_id": source_message_id,
                "failed": failed, "found": found}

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

        if "_fm_social_decide" in evt and is_owner and mtype == "private":
            approve = bool(evt["_fm_social_decide"])
            pend = [e for e in self.react.store.list_social_events("pending", 20)
                    if e.get("kind") in ("group_invite", "friend_request") and not e.get("simulated")]
            if not pend:
                await self._send_reply_chunks(mtype, target_id, ["现在没有待处理的好友申请或入群邀请。"])
                return
            ev = pend[0]
            if ev["kind"] == "group_invite":
                params = {"flag": ev.get("flag") or "", "sub_type": ev.get("sub_type") or "invite",
                          "approve": approve, "reason": ""}
                res = await self.send_action("set_group_add_request", params, timeout_s=10.0)
                if not (isinstance(res, dict) and res.get("status") == "ok"):
                    legacy = "invite:%s:%s" % (ev.get("group_id") or "", ev.get("user_id") or "")
                    res2 = await self.send_action("set_group_add_request", {**params, "flag": legacy}, timeout_s=10.0)
                    if isinstance(res2, dict) and res2.get("status") == "ok":
                        res = res2
                label = f"入群邀请（群 {ev.get(chr(103)+chr(114)+chr(111)+chr(117)+chr(112)+chr(95)+chr(105)+chr(100))}）"
            else:
                res = await self.send_action("set_friend_add_request",
                    {"flag": ev.get("flag") or "", "approve": approve, "remark": ""}, timeout_s=10.0)
                label = f"好友申请（{ev.get(chr(117)+chr(115)+chr(101)+chr(114)+chr(95)+chr(105)+chr(100))}）"
            if isinstance(res, dict) and res.get("status") == "ok":
                self.react.store.decide_social_event(ev["id"], "approved" if approve else "rejected",
                                                     decided_by="owner_qq_private")
                if approve and ev["kind"] == "group_invite":
                    self._register_group(str(ev.get("group_id") or ""), source="owner_qq_approve",
                                         name=self._group_display_name(str(ev.get("group_id") or "")), active=True)
                if approve:
                    _ik = ("intro_sent:group:" + str(ev.get("group_id") or "")) if ev["kind"] == "group_invite" else ("intro_sent:friend:" + str(ev.get("user_id") or ""))
                    if not self.react.store.get_kv(_ik):
                        self.react.store.set_kv(_ik, str(time.time()))
                        if ev["kind"] == "group_invite":
                            await self.send_action("send_group_msg", {"group_id": int(ev["group_id"]),
                                "message": "大家好，我是 FM。@我 就能聊天，也能发文、存图、点赞，群里有事喊我就行。"})
                        else:
                            await self.send_action("send_private_msg", {"user_id": int(ev["user_id"]),
                                "message": "你好，我是 FM。以后想聊天、查东西、发文存图，直接私聊我就行。"})
                await self._send_reply_chunks(mtype, target_id,
                    [f"好，{label}已{同意 if approve else 拒绝}，后台状态已同步。"])
            else:
                await self._send_reply_chunks(mtype, target_id,
                    [f"{label}{同意 if approve else 拒绝}没执行成功，QQ 侧拒绝了（邀请可能已失效），请让对方重新邀请，或在 QQ 里手动处理。后台仍是待审批。"])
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
                                        chat=chat_id, is_owner=is_owner, group=mtype == "group", send=send, recall=recall, sender=uid)
            return

        if "_fm_auto_collect_switch" in evt:
            switch = evt["_fm_auto_collect_switch"]
            if mtype != "group":
                message = "自动收集按群控制，在群里发「开启自动收集/关闭自动收集」即可。"
            else:
                store = self.react.store
                group_on = auto_collect_group_enabled(store, conv_key)
                if switch == "status":
                    if not auto_collect_global_enabled(store):
                        message = "自动收集已被后台全局关闭。"
                    elif store.get_kv(f"saved_image:{conv_key}", "1") == "0":
                        message = "本群存图已关闭，自动收集一并暂停。"
                    else:
                        message = ("本群自动收集当前已开启。" if group_on
                                   else "本群自动收集当前已关闭。")
                elif switch == group_on:
                    message = ("本群自动收集已经是开启状态。" if group_on
                               else "本群自动收集已经是关闭状态。")
                else:
                    store.set_kv(f"auto_collect:{conv_key}", "1" if switch else "0")
                    message = "自动收集已开启。" if switch else "自动收集已关闭。"
                    print(f"[fmbot-auto-collect] switch room={conv_key} "
                          f"enabled={switch} by={uid}", flush=True)
            await self._send_reply_chunks(mtype, target_id, [message])
            return

        if evt.get("_fm_plugin"):
            plugin_id, payload = evt["_fm_plugin"]

            async def send_text(message):
                await self._send_reply_chunks(mtype, target_id, [message])

            async def send_image(raw):
                await self._send_reply_chunks(mtype, target_id, [to_cq_image(raw)])

            async def send_record(raw):
                await self._send_reply_chunks(mtype, target_id, [to_cq_record(raw)])

            async def collect_images():
                return await self._collect_save_images(evt, img_urls or [], conv_key, uid)

            async def send_like(user_id):
                return await asyncio.to_thread(
                    self.react.tools.execute, "qq_like_max", {"user_id": user_id},
                    {"is_owner": is_owner, "conv_key": conv_key, "chat_kind": chat_kind,
                     "chat_id": chat_id, "sender_id": uid, "source": "qq"})

            async def resolve_name(user_id):
                return await self._like_target_label(gid, str(user_id), "")

            async def recall_message(message_id):
                if not re.fullmatch(r"-?[0-9]+", str(message_id)):
                    return False
                result = await self.send_action("delete_msg", {"message_id": int(message_id)})
                return result.get("status") == "ok"

            def list_sent(all_, sender):
                return self.react.store.recent_sent(conv_key, all_, sender=sender)

            def forget_sent(message_id):
                self.react.store.forget_sent(conv_key, message_id)

            event = self._plugin_event(evt, text, is_owner, img_urls, send={
                "send_text": send_text, "send_image": send_image, "send_record": send_record,
                "collect_images": collect_images, "send_like": send_like,
                "resolve_name": resolve_name, "recall_message": recall_message,
                "list_sent": list_sent, "forget_sent": forget_sent})
            handled = await self.plugins.execute(plugin_id, event, payload)
            if handled is not False or (payload or {}).get("stage") != "observe":
                return
            # observe 插件没处理（如复读没到条数）：继续原有逻辑
            if self.react.store.get_kv(f"agent:{conv_key}", "1") == "0" or not await asyncio.to_thread(self._group_gate_pass, text, gid):
                return

        typing_command = evt.get("_fm_typing_command")
        if typing_command is not None and typing_command.get("action") == "library_continue_explain":
            await self._send_reply_chunks(mtype, target_id, [_CONTINUE_EXPLAIN])
            return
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
        img_urls = ingress.images(conv_key, uid, img_urls or [], followup=bool(evt.get("_fm_followup")) or bool(re.search(r"什么时候|怎么回事|为什么|这张|这个|那个|刚才|上面|图里|图片|它呢|啥时候|何时", text or "")))

        all_imgs = list(img_urls or [])
        if reply_id:
            q_ctx, q_imgs = await self._fetch_quoted_context(reply_id, conv_key=conv_key)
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

        resolved_imgs = [self._archived_by_url.get(u, u) for u in all_imgs[:4]]
        downloads = await asyncio.gather(
            *(
                asyncio.to_thread(_download_image_data_uri, url, self.cfg)
                if url.startswith("media:fm_archive_")
                else asyncio.to_thread(_download_image_data_uri, url)
                for url in resolved_imgs
            )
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
                    mention_ids=evt.get("_fm_mention_targets") or [],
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
