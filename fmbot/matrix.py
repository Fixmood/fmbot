"""Native Matrix Client-Server v3 async driver with Markdown HTML rendering & room gating."""
from __future__ import annotations

import asyncio
import base64
import html
import json
import mimetypes
import re
import time
import uuid
from collections import deque
from urllib.parse import quote, urlencode
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from .chat_commands import chat_command, dispatch_chat_command, halt_task, registered_trigger, room_online, task_halt, progress_request, task_progress
from .plugin_api import MessageEvent
from .plugin_context import shared_plugin_host
from .behavior_admin import behavior_block_reason
from .chat_control import decode_huma, deletion_match, fix_codes, guarded_bot, huma_annotation
from .config import BotConfig, CredentialVault
from .persona import format_qq_reply, format_reply
from .react import ReactEngine
from .scoped_memory import legacy_bridge_qq_id
from .typing_quick import dispatch_typing_quick, typing_quick_command


def _inline_md_to_html(text: str) -> str:
    tokens: list[str] = []

    def _hold_code(m: re.Match) -> str:
        tokens.append(f"<code>{html.escape(m.group(1))}</code>")
        return f"\x00CODE{len(tokens) - 1}\x00"

    escaped = re.sub(r"`([^`\n]+?)`", _hold_code, html.escape(text, quote=False))
    escaped = re.sub(r"\*\*([^\n*]+?)\*\*", r"<strong>\1</strong>", escaped)
    escaped = re.sub(r"__([^\n_]+?)__", r"<strong>\1</strong>", escaped)
    escaped = re.sub(r"(?<!\*)\*([^\s*][^\n*]*?)(?<!\*)\*", r"<em>\1</em>", escaped)
    escaped = re.sub(
        r"\[([^\]\n]+)\]\((https?://[^\s)]+)\)",
        lambda m: f'<a href="{html.escape(m.group(2), quote=True)}">{m.group(1)}</a>',
        escaped,
    )
    for idx, tok in enumerate(tokens):
        escaped = escaped.replace(f"\x00CODE{idx}\x00", tok)
    return escaped


def markdown_to_matrix_html(text: str) -> str:
    """Convert Markdown to Matrix org.matrix.custom.html safely without extra dependencies."""
    raw = (text or "").strip()
    if not raw:
        return ""
    segs = re.split(r"(```[a-zA-Z0-9_-]*\n?[\s\S]*?```)", raw)
    out: list[str] = []
    for seg in segs:
        if seg.startswith("```") and seg.endswith("```"):
            inner = seg[3:-3]
            lang = ""
            if "\n" in inner:
                first, rest = inner.split("\n", 1)
                if re.fullmatch(r"[a-zA-Z0-9_-]{1,24}", first.strip()):
                    lang = first.strip()
                    inner = rest
            cls = f' class="language-{html.escape(lang, quote=True)}"' if lang else ""
            out.append(f"<pre><code{cls}>{html.escape(inner.strip(chr(10)))}</code></pre>")
            continue

        lines = seg.splitlines()
        i = 0
        while i < len(lines):
            ln = lines[i]
            s = ln.strip()
            if not s:
                i += 1
                continue
            hm = re.match(r"^(#{1,4})\s+(.*)$", s)
            if hm:
                lvl = len(hm.group(1))
                out.append(f"<h{lvl}>{_inline_md_to_html(hm.group(2).strip())}</h{lvl}>")
                i += 1
                continue
            if s.startswith("> "):
                quotes: list[str] = []
                while i < len(lines) and lines[i].strip().startswith("> "):
                    quotes.append(_inline_md_to_html(lines[i].strip()[2:]))
                    i += 1
                out.append("<blockquote>" + "<br/>".join(quotes) + "</blockquote>")
                continue
            if re.match(r"^[-*]\s+", s):
                items: list[str] = []
                while i < len(lines) and re.match(r"^\s*[-*]\s+", lines[i]):
                    li_txt = _inline_md_to_html(re.sub(r'^\s*[-*]\s+', '', lines[i]))
                    items.append(f"<li>{li_txt}</li>")
                    i += 1
                out.append("<ul>" + "".join(items) + "</ul>")
                continue
            if re.match(r"^\d+\.\s+", s):
                items = []
                while i < len(lines) and re.match(r"^\s*\d+\.\s+", lines[i]):
                    li_txt = _inline_md_to_html(re.sub(r'^\s*\d+\.\s+', '', lines[i]))
                    items.append(f"<li>{li_txt}</li>")
                    i += 1
                out.append("<ol>" + "".join(items) + "</ol>")
                continue
            para: list[str] = []
            while i < len(lines):
                cur = lines[i].strip()
                if not cur or re.match(r"^(#{1,4}\s+|[-*]\s+|\d+\.\s+|>\s+)", cur):
                    break
                para.append(_inline_md_to_html(cur))
                i += 1
            if para:
                out.append("<p>" + "<br/>".join(para) + "</p>")
    return "\n".join(out)


class MatrixClient:
    def __init__(self, cfg: BotConfig, vault: CredentialVault, react: ReactEngine, onebot=None):
        self.cfg = cfg
        # FM测试群桥接：MX 房间(自有 homeserver, 无外部傀儡桥) <-> QQ FM测试群。
        # runtime/config.json 为 root 所有，映射在此合并进共享 cfg，
        # onebot 侧读同一 cfg 对象；QQ->MX 走 relay_qq_to_mx 自有中继。
        # 该房间不再是 direct 私聊，改群语义（@fm/喊 fm 才回复，老大消息照常转发 QQ）。
        _test_room = "!yYDaMFzBUVAVayzPcb:matrix.fcxxz.com"
        if _test_room in (cfg.matrix_active_rooms or []):
            cfg.matrix_qq_bridges = {**(cfg.matrix_qq_bridges or {}), _test_room: "158408350"}
            cfg.matrix_direct_rooms = [r for r in (cfg.matrix_direct_rooms or []) if r != _test_room]
        self.vault = vault
        self.react = react
        self.onebot = onebot
        self._running = False
        self._loop: asyncio.AbstractEventLoop | None = None
        self._seen_event_ids: deque[str] = deque(maxlen=512)
        self._logged_event_ids: deque[str] = deque(maxlen=1024)
        self._member_names: dict[str, str] = {}
        self._qq_profiles: dict[str, str] = {}
        self._qq_profiles_mtime: float = 0.0
        self._event_images: dict[str, str] = {}
        self._event_texts: dict[str, tuple[str, str]] = {}
        self._event_qq_ids: dict[str, str] = {}
        self._start_ms = int(time.time() * 1000)
        self.plugins = shared_plugin_host(cfg, react)

    def _base_url(self) -> str:
        return (self.cfg.matrix_homeserver or "").rstrip("/")

    def _api_sync(self, method: str, path: str, body: dict | None = None, timeout_s: float = 35.0) -> dict:
        url = self._base_url() + path
        headers = {"Accept": "application/json"}
        tok = (self.vault.matrix_access_token or "").strip()
        if tok:
            headers["Authorization"] = f"Bearer {tok}"
        data = None
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = Request(url, data=data, headers=headers, method=method)
        try:
            with urlopen(req, timeout=timeout_s) as resp:
                return json.loads(resp.read().decode("utf-8", errors="replace"))
        except HTTPError as exc:
            body_err = exc.read().decode("utf-8", errors="replace")
            if "<html" in body_err.lower() or "<!doctype" in body_err.lower():
                body_err = "非 Matrix JSON 响应（疑似代理/网关拦截 homeserver）"
            else:
                body_err = " ".join(body_err.split())[:160]
            raise RuntimeError(f"HTTP {exc.code}: {body_err}") from exc

    def _ensure_login_sync(self) -> str:
        if self.vault.matrix_access_token:
            return self.vault.matrix_access_token
        cached_tok = self.react.store.get_kv("matrix_access_token", "").strip()
        if cached_tok:
            self.vault.matrix_access_token = cached_tok
            return cached_tok
        if not self.cfg.matrix_user or not self.vault.matrix_password:
            raise RuntimeError("missing matrix_user or matrix_password/access_token")
        payload = {
            "type": "m.login.password",
            "identifier": {"type": "m.id.user", "user": self.cfg.matrix_user},
            "password": self.vault.matrix_password,
            "device_id": self.cfg.matrix_device_id or "FMBot-Matrix",
        }
        res = self._api_sync("POST", "/_matrix/client/v3/login", payload, timeout_s=15.0)
        tok = str(res.get("access_token") or "").strip()
        if not tok:
            raise RuntimeError("matrix login returned empty access_token")
        self.vault.matrix_access_token = tok
        self.react.store.set_kv("matrix_access_token", tok)
        return tok

    def _upload_image_sync(self, url: str) -> tuple[str, str, int] | None:
        try:
            req = Request(url, headers={"User-Agent": "FMBot/1.0"})
            with urlopen(req, timeout=15.0) as resp:
                raw = resp.read(15 * 1024 * 1024)
                ctype = resp.headers.get_content_type() or mimetypes.guess_type(url)[0] or "image/jpeg"
            if not raw:
                return None
            fname = url.split("/")[-1].split("?")[0] or "image.jpg"
            up_url = self._base_url() + "/_matrix/media/v3/upload?" + urlencode({"filename": fname})
            up_req = Request(
                up_url,
                data=raw,
                headers={"Authorization": f"Bearer {self._ensure_login_sync()}", "Content-Type": ctype},
                method="POST",
            )
            with urlopen(up_req, timeout=20.0) as up_resp:
                obj = json.loads(up_resp.read().decode("utf-8", errors="ignore"))
            mxc = str(obj.get("content_uri") or "")
            return (mxc, ctype, len(raw)) if mxc.startswith("mxc://") else None
        except Exception:
            return None

    def send_media_bytes_sync(self, room_id: str, kind: str, raw: bytes, filename: str = "file.bin", mime: str = "application/octet-stream", *, mirror_to_qq: bool = True) -> dict:
        tok = self._ensure_login_sync()
        up_url = self._base_url() + "/_matrix/media/v3/upload?" + urlencode({"filename": filename})
        up_req = Request(up_url, data=raw, headers={"Authorization": f"Bearer {tok}", "Content-Type": mime}, method="POST")
        with urlopen(up_req, timeout=20.0) as up_resp:
            obj = json.loads(up_resp.read().decode("utf-8", errors="ignore"))
        mxc = str(obj.get("content_uri") or "")
        if not mxc.startswith("mxc://"):
            return {"ok": False, "error": "matrix upload failed"}
        mtype = "m.image" if kind == "image" else ("m.audio" if kind == "audio" else "m.file")
        txn = f"fm_{uuid.uuid4().hex[:12]}"
        payload = {"msgtype": mtype, "body": filename, "url": mxc, "info": {"mimetype": mime, "size": len(raw)}}
        res = self._api_sync("PUT", f"/_matrix/client/v3/rooms/{quote(room_id)}/send/m.room.message/{txn}", payload, timeout_s=15.0)
        if res.get("event_id"):
            self.react.store.record_sent(f"mx_room_{room_id}", str(res["event_id"]))
        # Mirror generated images to linked QQ group too!
        gid_str = str((self.cfg.matrix_qq_bridges or {}).get(room_id) or "").strip()
        if mirror_to_qq and kind == "image" and self.onebot and gid_str.isdigit():
            cq = "[CQ:image,file=base64://" + base64.b64encode(raw).decode("ascii") + "]"
            asyncio.run_coroutine_threadsafe(self.onebot.send_action("send_group_msg", {"group_id": int(gid_str), "message": cq}), self._loop) if self._loop else None
        return {"ok": bool(res.get("event_id")), "mxc": mxc, "res": res}

    def send_text_sync(self, room_id: str, text: str, reply_to: str = "", markdown: bool = True) -> dict:
        self._ensure_login_sync()
        raw = (text or "").strip()
        if not raw:
            return {"ok": True}

        # Extract any [image] URL blocks and upload as native m.image when possible
        img_urls = re.findall(r"\[image\]\s*(https?://\S+)", raw)
        text_only = re.sub(r"\[image\]\s*https?://\S+", "", raw).strip()
        last_res: dict = {"ok": True}

        for iu in img_urls[:3]:
            up = self._upload_image_sync(iu)
            txn = f"fm_{uuid.uuid4().hex[:12]}"
            if up:
                mxc, ctype, size = up
                payload: dict = {
                    "msgtype": "m.image",
                    "body": iu.split("/")[-1].split("?")[0] or "image.jpg",
                    "url": mxc,
                    "info": {"mimetype": ctype, "size": size},
                }
            else:
                payload = {"msgtype": "m.text", "body": iu}
            if reply_to:
                payload["m.relates_to"] = {"m.in_reply_to": {"event_id": reply_to}}
            last_res = self._api_sync(
                "PUT",
                f"/_matrix/client/v3/rooms/{quote(room_id)}/send/m.room.message/{txn}",
                payload,
                timeout_s=15.0,
            )
            if last_res.get("event_id"):
                self.react.store.record_sent(f"mx_room_{room_id}", str(last_res["event_id"]))

        if text_only:
            txn = f"fm_{uuid.uuid4().hex[:12]}"
            payload = {"msgtype": "m.text", "body": text_only}
            if markdown:
                rendered = markdown_to_matrix_html(text_only)
                if rendered:
                    payload["format"] = "org.matrix.custom.html"
                    payload["formatted_body"] = rendered
            if reply_to:
                payload["m.relates_to"] = {"m.in_reply_to": {"event_id": reply_to}}
            last_res = self._api_sync(
                "PUT",
                f"/_matrix/client/v3/rooms/{quote(room_id)}/send/m.room.message/{txn}",
                payload,
                timeout_s=15.0,
            )
            if last_res.get("event_id"):
                self.react.store.record_sent(f"mx_room_{room_id}", str(last_res["event_id"]))
        return last_res

    def send_literal_sync(self, room_id: str, text: str, txn: str) -> bool:
        return bool(self.send_literal_event_sync(room_id, text, txn))

    def send_literal_event_sync(self, room_id: str, text: str, txn: str) -> str:
        self._ensure_login_sync()
        path = f"/_matrix/client/v3/rooms/{quote(room_id, safe='')}/send/m.room.message/{quote(txn, safe='')}"
        result = self._api_sync("PUT", path, {"msgtype": "m.text", "body": text}, timeout_s=15.0)
        message_id = str(result.get("event_id") or "")
        if message_id:
            self.react.store.record_sent(f"mx_room_{room_id}", message_id)
        return message_id

    def redact_sync(self, room_id: str, message_id: str) -> bool:
        path = f"/_matrix/client/v3/rooms/{quote(room_id, safe='')}/redact/{quote(message_id, safe='')}/fm_{uuid.uuid4().hex}"
        try:
            result = self._api_sync("PUT", path, {})
        except (OSError, RuntimeError):
            return False
        return bool(result.get("event_id"))

    def is_claimed_room(self, room_id: str) -> bool:
        if not self.cfg.matrix_enabled:
            return False
        active = {str(x).strip() for x in self.cfg.matrix_active_rooms if str(x).strip()}
        return bool(active and room_id in active)

    def _gate_pass(self, text: str) -> bool:
        if not self.cfg.matrix_gate_enabled:
            return False
        if len(text.strip()) < 2:
            return False
        gate_msgs = [
            {
                "role": "system",
                "content": (
                    "你是 Matrix 多人群聊触发路由器。仅当群友明显在向机器人 FM 提问/求助，或非常适合自然简短接一句且不打扰正常交流时输出 YES；"
                    "群友日常互聊、鉴政、水群或未呼叫机器人时一律输出 NO。只输出 YES 或 NO。"
                ),
            },
            {"role": "user", "content": text[:300]},
        ]
        try:
            r = self.react.llm.chat(gate_msgs, tools=None, tier="fast")
            return r.get("ok") and str(r.get("content") or "").strip().upper().startswith("YES")
        except Exception:
            return False

    def _refresh_qq_profiles(self) -> None:
        fp = Path(self.cfg.memory_dir) / "qq" / "sender_profiles.json"
        try:
            if not fp.is_file():
                return
            mt = fp.stat().st_mtime
            if mt <= self._qq_profiles_mtime:
                return
            obj = json.loads(fp.read_text(encoding="utf-8", errors="ignore"))
            if isinstance(obj, dict):
                self._qq_profiles = {str(k): str(v.get("name") or k) for k, v in obj.items() if isinstance(v, dict)}
                self._qq_profiles_mtime = mt
        except Exception:
            pass

    def _onebot_claims_room(self, room_id: str) -> bool:
        if not self.cfg.onebot_enabled:
            return False
        bgid = str((self.cfg.matrix_qq_bridges or {}).get(room_id) or "").strip()
        return bool(bgid and bgid in {str(x).strip() for x in self.cfg.active_groups if str(x).strip()})

    def _is_owner_sender(self, sender: str) -> bool:
        s = (sender or "").strip()
        if not s:
            return False
        if s in {str(x).strip() for x in self.cfg.matrix_superusers if str(x).strip()}:
            return True
        qq_id = legacy_bridge_qq_id(s)
        return bool(qq_id) and qq_id in self.cfg.owner_ids

    def _resolve_sender_name(self, sender: str) -> str:
        s = (sender or "").strip()
        if not s:
            return "群友"
        m_qq = re.match(r"^@qq_(\d+):", s)
        if m_qq:
            qid = m_qq.group(1)
            self._refresh_qq_profiles()
            nm = self._qq_profiles.get(qid)
            return f"{nm}({qid})" if nm and nm != qid else qid
        if s in self._member_names:
            return self._member_names[s]
        return s.lstrip("@").split(":", 1)[0]


    # ---- MX event <-> QQ message_id mapping (for quote replies) ----
    def _remember_event_qq(self, event_id: str, qq_message_id) -> None:
        eid = str(event_id or "").strip()
        qid = str(qq_message_id or "").strip()
        if not eid or not re.fullmatch(r"-?\d+", qid):
            return
        self._event_qq_ids[eid] = qid
        if len(self._event_qq_ids) > 1024:
            self._event_qq_ids.pop(next(iter(self._event_qq_ids)), None)
        try:
            self.react.store.set_kv(f"mx_qq_msg:{eid}", qid)
            self.react.store.set_kv(f"qq_mx_msg:{qid}", eid)
        except Exception:
            pass

    def _qq_id_for_event(self, event_id: str) -> str:
        eid = str(event_id or "").strip()
        if not eid:
            return ""
        qid = self._event_qq_ids.get(eid, "")
        if not qid:
            try:
                qid = str(self.react.store.get_kv(f"mx_qq_msg:{eid}", "") or "").strip()
            except Exception:
                qid = ""
            if qid:
                self._event_qq_ids[eid] = qid
        return qid if re.fullmatch(r"-?\d+", qid or "") else ""

    @staticmethod
    def _norm_for_match(text: str) -> str:
        t = re.sub(r"\[CQ:[^\]]*\]", "", str(text or ""))
        t = t.replace("&#91;", "[").replace("&#93;", "]").replace("&amp;", "&")
        t = re.sub(r"\[([^\]]+)\]\(https?://[^)]+\)", r"\1", t)
        t = t.replace("**", "").replace("__", "")
        return re.sub(r"\s+", "", t).strip()

    @staticmethod
    def _strip_quote_fallback(body: str) -> str:
        lines = str(body or "").split("\n")
        while lines and lines[0].startswith("> "):
            lines.pop(0)
        return "\n".join(lines).strip() or str(body or "")

    def _qq_candidates(self, sender: str, body: str) -> tuple[set[str], list[str]]:
        """MX 发送者 -> QQ 侧可能的发送者 id 集合 + QQ 正文形态。

        傀儡 @qq_<id> 对应本人 QQ；FM 本体在 QQ 是 bot_qq 镜像；
        老大 MX 原生消息由 FM 以 bot_qq 转发，带「😼 Fixmood：」前缀。
        """
        s = (sender or "").strip()
        plain = self._strip_quote_fallback(body)
        m = re.match(r"^@qq_(\d+):", s)
        if m:
            return {m.group(1)}, [plain]
        bot_id = (self.cfg.matrix_bot_id or self.cfg.matrix_user or "").strip()
        if s and bot_id and s == bot_id:
            return ({str(self.cfg.bot_qq)} if self.cfg.bot_qq else set()), [plain]
        if self._is_owner_sender(s):
            ids = {str(self.cfg.bot_qq)} if self.cfg.bot_qq else set()
            ids.update(str(x) for x in (self.cfg.owner_ids or []) if str(x).strip())
            return ids, [f"😼 Fixmood：{plain}", plain]
        return set(), [plain]

    def _match_score(self, have: str, wants: list[str]) -> int:
        """0 不匹配，1 前缀匹配（分片），2 全等。"""
        if not have:
            return 0
        best = 0
        for want in wants:
            if not want:
                continue
            if have == want:
                return 2
            if len(want) >= 4 and (have.startswith(want[:80]) or want.startswith(have[:80])):
                best = max(best, 1)
        return best

    def _find_qq_message_id(self, room_id: str, sender: str, body: str, event_ts: float = 0.0) -> str:
        """映射未命中时按发送者+正文+时间窗反查 QQ message_id。

        先查 QQ 群归档（傀儡/群友消息）；FM 镜像与老大转发是 bot 自发，
        OneBot 不回声、不进归档，再走 get_group_msg_history 查真实群历史。
        """
        gid = str((self.cfg.matrix_qq_bridges or {}).get(room_id) or "").strip()
        if not gid.isdigit():
            return ""
        cand_ids, variants = self._qq_candidates(sender, body)
        wants = [self._norm_for_match(v) for v in variants]
        wants = [w for w in wants if w]
        if not cand_ids or not wants:
            return ""
        # QQ 对应消息与 MX 事件相隔通常几秒到几分钟；窗口放宽到 ±6 小时，
        # 同正文多条时取时间最接近的一条，避免引错旧消息。
        window = 6 * 3600.0

        def pick(rows: list[dict]) -> str:
            best: tuple[int, float, str] | None = None
            for row in rows:
                if str(row.get("sender_id") or "") not in cand_ids:
                    continue
                mid = str(row.get("message_id") or "").strip()
                if not re.fullmatch(r"-?\d+", mid):
                    continue
                score = self._match_score(self._norm_for_match(str(row.get("content") or "")), wants)
                if not score:
                    continue
                ts = float(row.get("created_at") or 0)
                dt = abs(ts - event_ts) if event_ts and ts else 0.0
                if event_ts and ts and dt > window:
                    continue
                key = (score, -dt, mid)
                if best is None or key > best:
                    best = key
            return best[2] if best else ""

        try:
            rows = self.react.store.recent_room_logs(f"qq_group_{gid}", limit=1000) or []
        except Exception:
            rows = []
        qid = pick([r for r in rows if isinstance(r, dict)])
        if qid:
            return qid
        return self._find_qq_message_id_history(gid, cand_ids, wants, event_ts, window, pick)

    def _find_qq_message_id_history(self, gid: str, cand_ids: set[str], wants: list[str],
                                    event_ts: float, window: float, pick) -> str:
        sync = getattr(self.onebot, "send_action_sync", None)
        if not callable(sync):
            return ""
        try:
            r = sync("get_group_msg_history", {"group_id": int(gid), "count": 100}, timeout_s=8.0)
        except Exception as exc:
            print(f"[fmbot-mx-qq] group history lookup failed: {type(exc).__name__}", flush=True)
            return ""
        if not isinstance(r, dict) or r.get("status") != "ok":
            print(f"[fmbot-mx-qq] group history lookup not ok: {str(r)[:160]}", flush=True)
            return ""
        data = r.get("data") if isinstance(r.get("data"), dict) else {}
        msgs = data.get("messages") if isinstance(data.get("messages"), list) else []
        rows: list[dict] = []
        for msg in msgs:
            if not isinstance(msg, dict):
                continue
            sender = msg.get("sender") if isinstance(msg.get("sender"), dict) else {}
            uid = str(msg.get("user_id") or sender.get("user_id") or "")
            raw = msg.get("raw_message")
            if not isinstance(raw, str) or not raw:
                raw = ""
                segs = msg.get("message") if isinstance(msg.get("message"), list) else []
                for seg in segs:
                    if isinstance(seg, dict) and seg.get("type") == "text":
                        raw += str((seg.get("data") or {}).get("text") or "")
            rows.append({
                "sender_id": uid,
                "message_id": str(msg.get("message_id") or ""),
                "content": raw,
                "created_at": float(msg.get("time") or 0),
            })
        return pick(rows)

    def _resolve_event_qq_id(self, room_id: str, event_id: str) -> str:
        """event_id -> QQ message_id：先映射，未命中取事件反查并回填映射。"""
        rep = str(event_id or "").strip()
        if not rep:
            return ""
        qid = self._qq_id_for_event(rep)
        if qid:
            return qid
        try:
            path = f"/_matrix/client/v3/rooms/{quote(room_id, safe='')}/event/{quote(rep, safe='')}"
            evt = self._api_sync("GET", path, None, 10.0)
            qid = self._find_qq_message_id(
                room_id, str(evt.get("sender") or ""),
                str((evt.get("content") or {}).get("body") or ""),
                event_ts=float(evt.get("origin_server_ts") or 0) / 1000.0,
            )
        except Exception:
            qid = ""
        if qid:
            self._remember_event_qq(rep, qid)
            print(f"[fmbot-mx-qq] quoted event backfilled: {rep} -> {qid}", flush=True)
        else:
            print(f"[fmbot-mx-qq] quoted event unresolved: {rep}", flush=True)
        return qid

    def _resolve_quoted_qq_id(self, room_id: str, content: dict) -> str:
        rel = content.get("m.relates_to") if isinstance(content.get("m.relates_to"), dict) else {}
        rep = str((rel.get("m.in_reply_to") or {}).get("event_id") or "") if isinstance(rel.get("m.in_reply_to"), dict) else ""
        if not rep:
            return ""
        return self._resolve_event_qq_id(room_id, rep)

    def _capture_room_log(self, room_id: str, evt: dict) -> None:
        if not self.is_claimed_room(room_id):
            return
        etype = str(evt.get("type") or "")
        if etype == "m.room.member":
            sk = str(evt.get("state_key") or "")
            dn = str(((evt.get("content") or {}).get("displayname") or "")).strip()
            if sk and dn:
                self._member_names[sk] = dn
            return
        if etype != "m.room.message":
            return
        eid = str(evt.get("event_id") or "")
        if not eid or eid in self._logged_event_ids:
            return
        self._logged_event_ids.append(eid)
        ts = int(evt.get("origin_server_ts") or 0)
        if ts and ts < self._start_ms - 5000:
            return
        sender = str(evt.get("sender") or "")
        bot_id = (self.cfg.matrix_bot_id or self.cfg.matrix_user or "").strip()
        if not sender or (bot_id and sender == bot_id):
            return
        if self.cfg.bot_qq and sender.startswith(f"@qq_{self.cfg.bot_qq}:"):
            return
        # Bridged QQ messages (@qq_ puppets) ARE captured so the MX room
        # archive/context stays in sync with the linked QQ group.
        # _should_handle_event still skips them to avoid double replies,
        # since OneBot already handles the QQ side directly.
        content = evt.get("content") if isinstance(evt.get("content"), dict) else {}
        mtype = str(content.get("msgtype") or "")
        body = str(content.get("body") or "").strip()
        if mtype == "m.image":
            mxc = str(content.get("url") or "").strip()
            if mxc.startswith("mxc://"):
                self._event_images[eid] = mxc
            body = f"[图片: {body}]" if body else "[图片]"
        elif mtype != "m.text" or not body:
            return
        who = self._resolve_sender_name(sender)
        self._event_texts[eid] = (who, body[:500])
        if len(self._event_texts) > 600:
            self._event_texts.pop(next(iter(self._event_texts)), None)
        self.react.store.add_room_log(f"mx_room_{room_id}", sender, who, body)
        if sender.startswith("@qq_"):
            qid = self._find_qq_message_id(room_id, sender, body)
            if qid:
                self._remember_event_qq(eid, qid)


    def _plugin_event(self, room_id, sender, text, is_owner, evt=None, send=None):
        content = (evt or {}).get("content") if isinstance((evt or {}).get("content"), dict) else {}
        mentions = ((content.get("m.mentions") or {}).get("user_ids") or []) if isinstance(content.get("m.mentions"), dict) else []
        bot_id = (self.cfg.matrix_bot_id or self.cfg.matrix_user or "").strip()
        is_direct = room_id in {str(x).strip() for x in self.cfg.matrix_direct_rooms if str(x).strip()}
        event = MessageEvent(
            text=text, room=f"mx_room_{room_id}", sender=sender,
            is_group=not is_direct, is_owner=is_owner,
            mentioned_bot=bool(bot_id and bot_id in mentions),
            at_others_only=bool(mentions) and bot_id not in mentions and not is_direct,
            mentions=[m for m in mentions if m != bot_id],
            addressed=is_direct or bool(bot_id and bot_id in mentions),
            sender_name=self._resolve_sender_name(sender),
            message_id=str((evt or {}).get("event_id") or ""), raw=evt)
        if send:
            for key, fn in send.items():
                setattr(event, key, fn)
        return event

    async def _dispatch_plugin(self, room_id, sender, text, is_owner, reply_to, plugin):
        plugin_id, payload = plugin
        conv_key = f"mx_room_{room_id}"

        async def send_text(message):
            await asyncio.to_thread(self.send_text_sync, room_id, message, "", False)

        async def recall_message(message_id):
            return await asyncio.to_thread(self.redact_sync, room_id, message_id)

        def list_sent(all_, sender_filter):
            return self.react.store.recent_sent(conv_key, all_, sender=sender_filter)

        def forget_sent(message_id):
            self.react.store.forget_sent(conv_key, message_id)

        event = self._plugin_event(room_id, sender, text, is_owner, send={
            "send_text": send_text, "recall_message": recall_message,
            "list_sent": list_sent, "forget_sent": forget_sent})
        return await self.plugins.execute(plugin_id, event, payload)

    def _should_handle_event(self, room_id: str, evt: dict) -> tuple[bool, str, bool, str]:
        if not self.is_claimed_room(room_id):
            return False, "", False, ""
        if evt.get("type") == "m.room.redaction":
            sender = str(evt.get("sender") or "")
            content = evt.get("content") if isinstance(evt.get("content"), dict) else {}
            target = str(evt.get("redacts") or content.get("redacts") or "")
            if sender and target:
                owner = sender in self.cfg.matrix_superusers
                self.react.store.stop_agents(f"mx_room_{room_id}", sender="" if owner else sender, message_id=target)
            return False, "", False, ""
        if str(evt.get("type") or "") != "m.room.message":
            return False, "", False, ""
        eid = str(evt.get("event_id") or "")
        if not eid or eid in self._seen_event_ids:
            return False, "", False, ""
        self._seen_event_ids.append(eid)

        ts = int(evt.get("origin_server_ts") or 0)
        if ts and ts < self._start_ms - 5000:
            return False, "", False, ""

        sender = str(evt.get("sender") or "")
        bot_id = (self.cfg.matrix_bot_id or self.cfg.matrix_user or "").strip()
        if not sender or (bot_id and sender == bot_id):
            return False, "", False, ""
        # echo guard for bridged own bot QQ or bridged QQ group already handled directly by OneBot
        if self.cfg.bot_qq and sender.startswith(f"@qq_{self.cfg.bot_qq}:"):
            return False, "", False, ""
        if sender.startswith("@qq_") and self._onebot_claims_room(room_id):
            return False, "", False, ""

        content = evt.get("content") if isinstance(evt.get("content"), dict) else {}
        msgtype = str(content.get("msgtype") or "")
        is_direct = room_id in {str(x).strip() for x in self.cfg.matrix_direct_rooms if str(x).strip()}
        if msgtype == "m.image" and is_direct and room_online(self.react.store, f"mx_room_{room_id}"):
            return True, "请看一下这张图片内容", self._is_owner_sender(sender), eid
        if msgtype != "m.text":
            return False, "", False, ""
        body = str(content.get("body") or "").strip()
        if not body:
            return False, "", False, ""

        if guarded_bot(self.react.store, sender, matrix=True):
            return False, "", False, ""
        if behavior_block_reason(self.react.store, sender, body,
                                 is_owner=self._is_owner_sender(sender), matrix=True):
            return False, "", False, ""
        if not is_direct and deletion_match(self.cfg, body):
            evt["_fm_delete_inbound"] = True
            return True, body, False, eid
        is_owner = self._is_owner_sender(sender)
        management_owner = sender in self.cfg.matrix_superusers
        command_text = body.replace(bot_id, "").strip() if bot_id else body
        _mx_mentions = ((content.get("m.mentions") or {}).get("user_ids") or []) if isinstance(content.get("m.mentions"), dict) else []
        _at_others_only = bool(_mx_mentions) and bot_id not in _mx_mentions and not is_direct
        command = None if _at_others_only else chat_command(command_text)
        if command is not None:
            evt["_fm_admin_command"] = command
            return True, command_text, management_owner, eid
        routed = self.plugins.route(
            self._plugin_event(room_id, sender, command_text, management_owner, evt), stage="early",
            only={"repeat-follow", "recall", "dream-diary"})
        if routed is not None:
            if routed[1].action == "ignore":
                return False, "", False, ""
            evt["_fm_plugin"] = (routed[0], routed[1].payload)
            return True, command_text, management_owner, eid
        if not _at_others_only and progress_request(command_text):
            evt["_fm_progress"] = True
            return True, command_text, management_owner, eid
        if command_text == "/stop" and management_owner:
            return True, command_text, True, eid
        if not room_online(self.react.store, f"mx_room_{room_id}"):
            return False, "", False, ""
        routed = self.plugins.route(
            self._plugin_event(room_id, sender, command_text, is_owner, evt), stage="late",
            only={"dream-diary"})
        if routed is not None and routed[1].action == "handled":
            evt["_fm_plugin"] = (routed[0], routed[1].payload)
            return True, command_text, is_owner, eid
        if body == "fix" and not _at_others_only:
            evt["_fm_huma_annotate"] = True
            return True, body, is_owner, eid
        codes = None if _at_others_only else fix_codes(body)
        if codes is not None:
            evt["_fm_huma_codes"] = codes
            return True, body, is_owner, eid
        # Ignore typical bot/relay prefix replies like "* FM，..." to prevent bot-to-bot loops
        if body.startswith("* ") and any(k in body for k in ("不用", "收到", "没问题", "已忽略")):
            return False, "", False, ""

        mentions = ((content.get("m.mentions") or {}).get("user_ids") or []) if isinstance(content.get("m.mentions"), dict) else []
        rel = content.get("m.relates_to") if isinstance(content.get("m.relates_to"), dict) else {}
        reply_evt = str((rel.get("m.in_reply_to") or {}).get("event_id") or "") if isinstance(rel.get("m.in_reply_to"), dict) else ""

        addressed = False
        if bot_id and (bot_id in mentions or bot_id in body):
            addressed = True
        elif self.react.store.is_bot_reply(f"mx_room_{room_id}", reply_evt):
            # Skip one-word/bot ack replies when replying to FM
            if body not in ("收到", "好", "好的", "ok", "OK", "嗯", "咦") and not body.startswith("* "):
                addressed = True
        elif re.match(r"^(?:@?(?:fm(?:bot)?))(?:$|[\s,:，：?!？！~～]|[^\x00-\x7f])", body, flags=re.IGNORECASE):
            addressed = True

        cleaned = body
        if bot_id:
            cleaned = cleaned.replace(bot_id, "").strip()
        if re.match(r"^(?:@?(?:fm(?:bot)?))(?:$|[\s,:，：?!？！~～]|[^\x00-\x7f])", cleaned, flags=re.IGNORECASE):
            cleaned = re.sub(r"^(?:@?(?:fm(?:bot)?))[,，:：\s]*", "", cleaned, count=1, flags=re.IGNORECASE).strip()
        if not cleaned:
            cleaned = "在呢？" if addressed else ""

        trigger = registered_trigger(self.react.store, f"mx_room_{room_id}", body)
        if trigger is not None:
            addressed, cleaned = True, trigger
        if addressed and progress_request(cleaned):
            evt["_fm_progress"] = True
            return True, cleaned, management_owner, eid
        halt = task_halt(cleaned) if addressed or is_direct else ""
        if halt:
            evt["_fm_task_halt"] = halt
            return True, cleaned, is_owner, eid
        evt["_fm_addressed"] = addressed or is_direct
        command = typing_quick_command(body, addressed=addressed or is_direct)
        if command is None and addressed and cleaned != body:
            command = typing_quick_command(cleaned, addressed=True)
        if command is not None:
            evt["_fm_typing_command"] = command
            return True, cleaned, is_owner, eid
        if is_direct:
            return True, body, is_owner, eid
        room = f"mx_room_{room_id}"
        agent_enabled = self.react.store.get_kv(f"agent:{room}", "1") != "0"
        followup = agent_enabled and not addressed and not mentions and (
            self.react.store.ingress.pending(room, sender) or self.react.store.claim_followup(room, sender)
        )
        if agent_enabled and (addressed or followup):
            evt["_fm_followup"] = followup
            return True, cleaned, is_owner, eid
        if not mentions and not reply_evt and cleaned == body:
            routed = self.plugins.route(
                self._plugin_event(room_id, sender, cleaned, is_owner, evt), stage="observe",
                only={"repeat-follow"})
            if routed is not None and routed[1].action == "handled":
                evt["_fm_plugin"] = (routed[0], {**(routed[1].payload or {}), "stage": "observe"})
                return True, cleaned, is_owner, eid
        if agent_enabled and self._gate_pass(cleaned):
            return True, cleaned, is_owner, eid
        return False, "", False, ""

    async def _annotate_huma(self, room: str, evt: dict) -> None:
        content = evt.get("content") or {}
        reply = ((content.get("m.relates_to") or {}).get("m.in_reply_to") or {}).get("event_id")
        if isinstance(reply, str) and reply.startswith("$"):
            try:
                path = f"/_matrix/client/v3/rooms/{quote(room, safe='')}/event/{quote(reply, safe='')}"
                quoted = await asyncio.to_thread(self._api_sync, "GET", path)
                body = (quoted.get("content") or {}).get("body")
                if isinstance(body, str) and body.strip():
                    image, mime = await asyncio.to_thread(huma_annotation, self.cfg, body)
                    if image and mime.startswith("image/"):
                        await asyncio.to_thread(self.send_media_bytes_sync, room, "image", image,
                                                filename="huma.png", mime=mime, mirror_to_qq=False)
                        return
            except (OSError, ValueError, RuntimeError):
                pass
        await asyncio.to_thread(self.send_text_sync, room, "请引用当前房间中的文字后发送 fix。", "", False)

    async def _dispatch(self, room_id: str, sender: str, text: str, is_owner: bool, reply_to: str, img_mxc: str = "", typing_command: dict | None = None, *, admin_command: tuple[str, str] | None = None, plugin=None, thread_reply: str = "", halt: str = "", addressed: bool = False, followup: bool = False, progress: bool = False) -> None:
        conv_key = f"mx_room_{room_id}"
        if progress:
            answer = task_progress(self.react.store, conv_key, sender, is_owner)
            await asyncio.to_thread(self.send_text_sync, room_id, answer, reply_to, False)
            return
        if halt:
            result = halt_task(self.react.store, conv_key, sender, is_owner, halt, thread_reply)
            await asyncio.to_thread(self.send_text_sync, room_id, result, reply_to, False)
            return
        management_owner = is_owner and sender in self.cfg.matrix_superusers
        if admin_command is not None or typing_command is not None:
            async def send(message):
                if typing_command and (typing_command.get("action", "").startswith("novel_") or "[image]" in message):
                    return await asyncio.to_thread(self.send_literal_event_sync, room_id, message, f"fm-typing-{uuid.uuid4().hex}")
                result = await asyncio.to_thread(self.send_text_sync, room_id, message, "", False)
                return str(result.get("event_id") or "")

            async def recall(message_id):
                return await asyncio.to_thread(self.redact_sync, room_id, message_id)

            if admin_command is not None:
                await dispatch_chat_command(admin_command, store=self.react.store, cfg=self.cfg, room=conv_key,
                                            chat=room_id, is_owner=management_owner,
                                            group=True, send=send, recall=recall, sender=sender)
                return

            await dispatch_typing_quick(self.react.tools, typing_command, {
                "source": "matrix", "chat_kind": "private" if room_id in self.cfg.matrix_direct_rooms else "group",
                "chat_id": room_id, "typing_group_id": self.cfg.matrix_qq_bridges.get(room_id, room_id),
                "sender_id": sender, "sender_name": self._resolve_sender_name(sender),
                "is_owner": is_owner, "conv_key": conv_key, "typing_quick": True, "message_id": reply_to,
            }, send, recall, llm=self.react.llm)
            return
        if plugin is not None:
            handled = await self._dispatch_plugin(room_id, sender, text, is_owner, reply_to, plugin)
            if handled is not False or (plugin[1] or {}).get("stage") != "observe":
                return
            if self.react.store.get_kv(f"agent:{conv_key}", "1") == "0" or not await asyncio.to_thread(self._gate_pass, text):
                return

        quick = await asyncio.to_thread(self.react.try_quick_command, text, conv_key, management_owner, "group", room_id,
                                        scope_override=f"matrix:room:{room_id}")
        if quick is not None or (management_owner and text.startswith("/")):
            await asyncio.to_thread(self.send_text_sync, room_id, quick or "未知快捷指令。", reply_to, True)
            return

        if addressed and not img_mxc and self.react.store.steer_agent(conv_key, sender, text, thread_reply):
            return

        ingress = self.react.store.ingress
        images = [img_mxc] if img_mxc else []
        if self._running and not thread_reply:
            merged = await ingress.merge(conv_key, sender, text, images)
            if merged is None:
                return
            text, images = merged
        images = ingress.images(conv_key, sender, images, followup=followup, text=text)
        data_uris = []
        for image in images:
            if image.startswith("mxc://"):
                raw = await asyncio.to_thread(self._download_mxc_sync, image)
                if raw:
                    data_uris.append("data:image/jpeg;base64," + base64.b64encode(raw).decode("ascii"))

        def _pre_ack(ack_txt: str) -> None:
            if ack_txt:
                self.send_text_sync(room_id, ack_txt, reply_to, True)

        async with self.react.store.group_run(conv_key):
            with self.react.store.conversation_thread(conv_key, sender, thread_reply):
                res = await asyncio.to_thread(
                    self.react.run,
                    text,
                    conv_key,
                    is_owner,
                    "matrix",
                    None,
                    "smart",
                    "",
                    False,
                    "private" if room_id in self.cfg.matrix_direct_rooms else "group",
                    room_id,
                    sender,
                    None,
                    _pre_ack,
                    data_uris,
                    "主人 Fixmood(Fix哥)" if is_owner else self._resolve_sender_name(sender),
                    message_id=reply_to,
                )
                if res.get("cancelled"):
                    return
                ans = str(res.get("answer") or "").strip()
                is_hl = bool(res.get("humanlike", False))
                chunks = format_reply(ans, is_hl=is_hl, platform="matrix")
                mx_event_ids: list[str] = []
                for idx, chunk in enumerate(chunks):
                    res_send = await asyncio.to_thread(self.send_text_sync, room_id, chunk, reply_to if idx == 0 else "", True)
                    mx_event_ids.append(str((res_send or {}).get("event_id") or ""))
                    if idx + 1 < len(chunks):
                        await asyncio.sleep(0.35)
                if ans:
                    if addressed:
                        self.react.store.open_followup(conv_key, sender)
                    self.react.store.add_room_log(conv_key, self.cfg.matrix_bot_id or '@fm', 'FM', ans)
        qq_ids = await self._mirror_to_qq(room_id, sender, ans, is_hl, reply_event_id=reply_to)
        for i, mx_eid in enumerate(mx_event_ids if ans else []):
            if qq_ids:
                self._remember_event_qq(mx_eid, qq_ids[min(i, len(qq_ids) - 1)])

    def _download_mxc_sync(self, mxc_url: str) -> bytes | None:
        m = re.match(r"^mxc://([^/]+)/([^/?#]+)", (mxc_url or "").strip())
        if not m:
            return None
        srv, mid = quote(m.group(1)), quote(m.group(2))
        tok = self._ensure_login_sync()
        for path in (
            f"/_matrix/client/v1/media/download/{srv}/{mid}",
            f"/_matrix/media/v3/download/{srv}/{mid}",
        ):
            try:
                req = Request(self._base_url() + path, headers={"Authorization": f"Bearer {tok}", "User-Agent": "FMBot/1.0"})
                with urlopen(req, timeout=20.0) as resp:
                    raw = resp.read(12 * 1024 * 1024)
                if raw:
                    return raw
            except Exception:
                continue
        return None


    def relay_qq_to_mx(self, room_id: str, uid: str, sender_name: str, text: str,
                       img_urls: list[str] | None = None, reply_qq_id: str = "",
                       qq_message_id: str = "") -> None:
        """自有桥 QQ->MX：无外部傀儡桥时把 QQ 群消息以 FM 身份转发进 MX 房间。

        正文带发送者名前缀；引用关系经 qq_mx_msg 反向映射还原；
        转发出的 MX 事件与 QQ message_id 互记映射，供之后 MX 引用回复。
        同步阻塞（网络 IO），调用方放线程里跑。
        """
        try:
            reply_eid = ""
            if reply_qq_id:
                reply_eid = str(self.react.store.get_kv(f"qq_mx_msg:{reply_qq_id}", "") or "").strip()
            body = (text or "").strip()
            name = (sender_name or uid or "群友").strip()
            event_id = ""
            if body:
                res = self.send_text_sync(room_id, f"{name}：{body}", reply_eid, False)
                event_id = str((res or {}).get("event_id") or "")
            for url in (img_urls or [])[:4]:
                raw = None
                try:
                    req = Request(url, headers={"User-Agent": "FMBot/1.0"})
                    with urlopen(req, timeout=15.0) as resp:
                        raw = resp.read(12 * 1024 * 1024)
                except Exception:
                    raw = None
                if raw:
                    res = self.send_media_bytes_sync(room_id, "image", raw, filename="qq.jpg",
                                                     mime="image/jpeg", mirror_to_qq=False)
                    event_id = event_id or str(((res or {}).get("res") or {}).get("event_id") or "")
                elif not body:
                    res = self.send_text_sync(room_id, f"{name}：[图片]", reply_eid, False)
                    event_id = event_id or str((res or {}).get("event_id") or "")
            if event_id and qq_message_id:
                self._remember_event_qq(event_id, qq_message_id)
            log_txt = (body + (" [图片]" if img_urls and "[图片]" not in body else "")).strip()
            if log_txt:
                self.react.store.add_room_log(f"mx_room_{room_id}", f"qq:{uid}", name, log_txt)
            print(f"[fmbot-qq-mx] relayed qq {qq_message_id} -> mx {event_id or '-'}", flush=True)
        except Exception as exc:
            print(f"[fmbot-qq-mx] relay error: {type(exc).__name__}: {exc}", flush=True)

    async def _relay_owner_to_qq(self, room_id: str, sender: str, evt: dict) -> None:
        if not self.onebot or not isinstance(evt, dict):
            return
        if sender not in {str(x).strip() for x in self.cfg.matrix_superusers if str(x).strip()}:
            return
        gid_str = str((self.cfg.matrix_qq_bridges or {}).get(room_id) or "").strip()
        if not gid_str or not gid_str.isdigit():
            return
        content = evt.get("content") if isinstance(evt.get("content"), dict) else {}
        mtype = str(content.get("msgtype") or "")
        body = str(content.get("body") or "").strip()
        quoted_qq = ""
        if mtype == "m.text":
            if not body or body in ("/reset", "重置对话", "清空记忆", "开启拟人模式", "打开拟人模式", "拟人模式开启", "关闭拟人模式", "退出拟人模式", "平常模式", "现在什么模型", "当前模型", "查看模型") or (len(body) <= 16 and any(w in body for w in ("用", "切", "换")) and any(m in body.lower() for m in ("codex", "deepseek", "gemini", "agy", "gpt"))):
                return
            plain = body
            rel0 = content.get("m.relates_to") if isinstance(content.get("m.relates_to"), dict) else {}
            if isinstance(rel0.get("m.in_reply_to"), dict):
                lines = plain.split("\n")
                while lines and lines[0].startswith("> "):
                    lines.pop(0)
                plain = "\n".join(lines).strip() or plain
            quoted_qq = await asyncio.to_thread(self._resolve_quoted_qq_id, room_id, content)
            prefix = f"[CQ:reply,id={quoted_qq}]" if quoted_qq else ""
            msg_out = f"{prefix}😼 Fixmood：{plain}"
        elif mtype == "m.image":
            mxc = str(content.get("url") or "").strip()
            raw = await asyncio.to_thread(self._download_mxc_sync, mxc)
            if not raw:
                return
            b64 = base64.b64encode(raw).decode("ascii")
            is_auto_fname = bool(re.fullmatch(r"(?:image|screenshot|img|photo|pic)[_-]?\d*\.(?:png|jpe?g|gif|webp)", body, flags=re.IGNORECASE))
            cap = "" if (not body or is_auto_fname) else (body + " ")
            quoted_qq = await asyncio.to_thread(self._resolve_quoted_qq_id, room_id, content)
            prefix = f"[CQ:reply,id={quoted_qq}]" if quoted_qq else ""
            msg_out = f"{prefix}😼 Fixmood：{cap}[CQ:image,file=base64://{b64}]"
        else:
            return
        try:
            r = await self.onebot.send_action("send_group_msg", {"group_id": int(gid_str), "message": msg_out})
            if isinstance(r, dict) and r.get("status") != "ok":
                print(f"[fmbot-mx-qq] owner relay failed: {r}", flush=True)
            elif isinstance(r, dict):
                self._remember_event_qq(str(evt.get("event_id") or ""),
                                        str((r.get("data") or {}).get("message_id") or ""))
                if quoted_qq:
                    print(f"[fmbot-mx-qq] owner relay quote applied: -> {quoted_qq}", flush=True)
        except Exception as exc:
            print(f"[fmbot-mx-qq] owner relay error: {exc}", flush=True)

    async def _mirror_to_qq(self, room_id: str, sender: str, raw_answer: str, is_hl: bool, reply_event_id: str = "") -> list[str]:
        if not self.onebot or not raw_answer:
            return []
        gid_str = str((self.cfg.matrix_qq_bridges or {}).get(room_id) or "").strip()
        if not gid_str or not gid_str.isdigit():
            return []
        qq_chunks = format_qq_reply(raw_answer, is_hl=is_hl)
        if not qq_chunks:
            return []
        if reply_event_id:
            # 映射可能还没记上（老大转发与 FM 回复并发），未命中走反查回填
            quoted_qq = await asyncio.to_thread(self._resolve_event_qq_id, room_id, reply_event_id)
            if quoted_qq:
                qq_chunks[0] = f"[CQ:reply,id={quoted_qq}]" + qq_chunks[0]
                print(f"[fmbot-mx-qq] mirror quote applied: {reply_event_id} -> {quoted_qq}", flush=True)
        if not self._is_owner_sender(sender):
            m_qq = re.match(r"^@qq_(\d+):", sender or "")
            if m_qq:
                qq_chunks[0] = f"[CQ:at,qq={m_qq.group(1)}] " + qq_chunks[0]
            else:
                uname = (sender or "").lstrip("@").split(":", 1)[0].strip()
                if uname:
                    qq_chunks[0] = f"@{uname} " + qq_chunks[0]
        target_gid = int(gid_str)
        sent_ids: list[str] = []
        for chunk in qq_chunks:
            try:
                r = await self.onebot.send_action("send_group_msg", {"group_id": target_gid, "message": chunk})
                if isinstance(r, dict) and r.get("status") != "ok":
                    print(f"[fmbot-mx-qq] mirror send failed: {r}", flush=True)
                elif isinstance(r, dict):
                    mid = str((r.get("data") or {}).get("message_id") or "")
                    if mid:
                        sent_ids.append(mid)
            except Exception as exc:
                print(f"[fmbot-mx-qq] mirror send error: {exc}", flush=True)
            await asyncio.sleep(0.35)
        return sent_ids

    async def run_forever(self) -> None:
        if not self.cfg.matrix_enabled:
            return
        self._running = True
        self._loop = asyncio.get_running_loop()
        sync_filter = json.dumps({"room": {"timeline": {"limit": 10}, "ephemeral": {"types": []}}}, separators=(",", ":"))
        while self._running:
            try:
                await asyncio.to_thread(self._ensure_login_sync)
                since = self.react.store.get_kv("matrix_next_batch", "")
                if not since:
                    init_qs = urlencode({"timeout": 0, "filter": sync_filter})
                    init_res = await asyncio.to_thread(self._api_sync, "GET", f"/_matrix/client/v3/sync?{init_qs}", None, 15.0)
                    since = str(init_res.get("next_batch") or "")
                    if since:
                        self.react.store.set_kv("matrix_next_batch", since)
                    print(f"[fmbot-matrix] initialized sync cursor for {self.cfg.matrix_bot_id} rooms={len(self.cfg.matrix_active_rooms)}", flush=True)

                while self._running:
                    qs = urlencode({"since": since, "timeout": 25000, "filter": sync_filter}) if since else urlencode({"timeout": 25000, "filter": sync_filter})
                    res = await asyncio.to_thread(self._api_sync, "GET", f"/_matrix/client/v3/sync?{qs}", None, 35.0)
                    nxt = str(res.get("next_batch") or "")
                    if nxt and nxt != since:
                        since = nxt
                        self.react.store.set_kv("matrix_next_batch", since)

                    joined = ((res.get("rooms") or {}).get("join") or {}) if isinstance(res.get("rooms"), dict) else {}
                    for room_id, rdata in joined.items():
                        if isinstance(rdata, dict):
                            for se in ((rdata.get("state") or {}).get("events") or []):
                                if isinstance(se, dict):
                                    self._capture_room_log(room_id, se)
                        events = ((rdata.get("timeline") or {}).get("events") or []) if isinstance(rdata, dict) else []
                        for evt in events:
                            if not isinstance(evt, dict):
                                continue
                            await asyncio.to_thread(self._capture_room_log, room_id, evt)
                            ok, txt, is_owner, eid = await asyncio.to_thread(self._should_handle_event, room_id, evt)
                            sender_now = str((evt or {}).get("sender") or "")
                            content_now = (evt or {}).get("content") if isinstance((evt or {}).get("content"), dict) else {}
                            mtype_now = str(content_now.get("msgtype") or "")
                            if evt.get("_fm_delete_inbound"):
                                await asyncio.to_thread(self.redact_sync, room_id, eid)
                                continue
                            if evt.get("_fm_huma_annotate"):
                                await self._annotate_huma(room_id, evt)
                                continue
                            if "_fm_huma_codes" in evt:
                                answer = await asyncio.to_thread(decode_huma, self.cfg, evt["_fm_huma_codes"], is_owner)
                                await asyncio.to_thread(self.send_text_sync, room_id, answer, "", False)
                                continue
                            command = evt.get("_fm_typing_command")
                            admin = evt.get("_fm_admin_command")
                            plugin = evt.get("_fm_plugin")
                            halt = evt.get("_fm_task_halt") or ""
                            progress = bool(evt.get("_fm_progress"))
                            if (
                                command is None and admin is None and plugin is None and not halt and not progress and not (is_owner and txt.startswith("/"))
                                and room_online(self.react.store, f"mx_room_{room_id}")
                                and self.is_claimed_room(room_id)
                                and str((evt or {}).get("type") or "") == "m.room.message"
                                and mtype_now in ("m.text", "m.image")
                                and int((evt or {}).get("origin_server_ts") or 0) >= self._start_ms - 5000
                                and sender_now in {str(x).strip() for x in self.cfg.matrix_superusers if str(x).strip()}
                                and (not self.cfg.bot_qq or not sender_now.startswith(f"@qq_{self.cfg.bot_qq}:"))
                            ):
                                asyncio.create_task(self._relay_owner_to_qq(room_id, sender_now, evt))
                            if ok and txt:
                                c_now = (evt or {}).get("content") if isinstance((evt or {}).get("content"), dict) else {}
                                r_now = (c_now.get("m.relates_to") or {}).get("m.in_reply_to") if isinstance(c_now.get("m.relates_to"), dict) else {}
                                rep_eid = str((r_now or {}).get("event_id") or "") if isinstance(r_now, dict) else ""
                                img_mxc = str(c_now.get("url") or "") if str(c_now.get("msgtype") or "") == "m.image" else self._event_images.get(rep_eid, "")
                                q_info = self._event_texts.get(rep_eid) if rep_eid else None
                                txt_in = f"[引用 {q_info[0]} 的消息：{q_info[1]}]\n{txt}" if (q_info and q_info[1]) else txt
                                args = (room_id, sender_now, txt_in, is_owner, eid, img_mxc)
                                if command is not None or admin is not None or plugin is not None or progress or (is_owner and txt.startswith("/")):
                                    asyncio.create_task(self._dispatch(room_id, sender_now, txt, is_owner, eid, img_mxc,
                                                                       typing_command=command, admin_command=admin, plugin=plugin, progress=progress))
                                else:
                                    asyncio.create_task(self._dispatch(*args, thread_reply=rep_eid, halt=halt,
                                                                       addressed=bool(evt.get("_fm_addressed")), followup=bool(evt.get("_fm_followup"))))
            except Exception as exc:
                msg = str(exc)
                if "401" in msg or "M_UNKNOWN_TOKEN" in msg:
                    self.vault.matrix_access_token = ""
                    self.react.store.set_kv("matrix_access_token", "")
                wait_s = 5
                if "429" in msg:
                    m_ra = re.search(r'"retry_after_ms"\s*:\s*(\d+)', msg)
                    wait_s = max(30, min(600, (int(m_ra.group(1)) // 1000) + 3)) if m_ra else 90
                print(f"[fmbot-matrix] sync retry in {wait_s}s ({self.vault.redact(msg)})", flush=True)
                await asyncio.sleep(wait_s)
