#!/usr/bin/env python3
"""Small FM Control Center API and static file server."""

from __future__ import annotations

import gzip
import json
import hashlib
import mimetypes
import os
import re
import secrets
import threading
import time
import subprocess
import sys
import tomllib
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse, unquote
from urllib.request import Request, urlopen
from urllib.error import HTTPError


ROOT = Path(__file__).resolve().parent
STATE_PATH = Path(os.environ.get("FM_ADMIN_STATE", "/data/fm-admin-state.json"))
AUTH_PATH = Path(os.environ.get("FM_ADMIN_AUTH", str(STATE_PATH.parent / "auth.json")))
DOMAIN_URL = os.environ.get("FM_DOMAIN_URL", "http://127.0.0.1:8077").rstrip("/")
FMBOT_URL = os.environ.get("FM_BOT_URL", "http://172.20.0.1:18800").rstrip("/")

def _fmbot_service_token() -> str:
    token = os.environ.get("FM_BOT_SERVICE_TOKEN", "").strip()
    if token:
        return token
    try:
        with open("/data/fmbot-service-token", encoding="utf-8") as fh:
            return fh.read().strip()
    except Exception:
        return ""



_COUNTS_CACHE={}
_COUNTS_CACHE_PATHS=("/v1/admin/groups/counts","/v1/admin/overview","/v1/config","/v1/admin/members")
_COUNTS_CACHE_MAX=64

def _counts_cache_put(path, value):
    # 只缓存白名单路径（带 query 的变体也算），总量封顶、淘汰最旧，避免任意 GET 把缓存撑爆。
    if path.split("?")[0] not in _COUNTS_CACHE_PATHS:
        return
    import time as _t
    _COUNTS_CACHE[path]=(_t.time(),value)
    while len(_COUNTS_CACHE)>_COUNTS_CACHE_MAX:
        _COUNTS_CACHE.pop(min(_COUNTS_CACHE, key=lambda k: _COUNTS_CACHE[k][0]), None)

def _fmbot_req(method: str, path: str, payload: dict | None = None, timeout: float = 15.0) -> dict:
    import time as _t
    if method=="GET" and path.split("?")[0] in _COUNTS_CACHE_PATHS:
        _ent=_COUNTS_CACHE.get(path)
        if _ent and _t.time()-_ent[0]<(30.0 if "counts" in path or "overview" in path else 60.0):
            return _ent[1]
    url = FMBOT_URL + path
    hdrs = {"Accept": "application/json"}
    _tok = _fmbot_service_token()
    if _tok:
        hdrs["Authorization"] = "Bearer " + _tok
    data = None
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        hdrs["Content-Type"] = "application/json"
    req = Request(url, data=data, headers=hdrs, method=method)
    try:
        with urlopen(req, timeout=timeout) as resp:
            _parsed=json.loads(resp.read().decode("utf-8", errors="replace"))
            if method=="GET" and isinstance(_parsed,dict):
                _counts_cache_put(path,_parsed)
            return _parsed
    except HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        try:
            return json.loads(body)
        except Exception:
            return {"ok": False, "error": f"HTTP {exc.code}: {body[:300]}"}
    except Exception as exc:
        return {"ok": False, "error": f"fmbot unreachable: {exc}"}
RPC_ENABLED = os.environ.get("FM_RPC_ENABLED", "false").strip().lower() in {"1", "true", "yes", "on"}
RPC_HOST = os.environ.get("FM_RPC_HOST", "127.0.0.1")
RPC_PORT = int(os.environ.get("FM_RPC_PORT", "38765"))
RPC_TOKEN = os.environ.get("FM_RPC_TOKEN", "").strip()
RPC_TIMEOUT = float(os.environ.get("FM_RPC_TIMEOUT", "4"))
RUNTIME_CONFIG = os.environ.get("FM_RUNTIME_CONFIG", "").strip()
LOCK = threading.RLock()
SESSIONS_PATH = STATE_PATH.parent / "sessions.json"
SESSIONS: dict[str, dict] = {}
LOGIN_FAILURES: dict[str, list[float]] = {}
SESSION_TTL = 30 * 24 * 60 * 60
LOGIN_LOCKOUT_AFTER = 5
LOGIN_LOCKOUT_SECONDS = 60
# v4：全接口限流（按登录 session 计数；令牌桶 = 平均 RATE_LIMIT_PER_MIN 次/分钟，
# 突发容量 RATE_LIMIT_BURST）。默认 60 次/分钟 + 突发 120，环境变量可调，
# 自检/内部探针带 X-FM-Selftest: 1 头不计数。
RATE_LIMIT_PER_MIN = max(1, int(os.environ.get("FM_ADMIN_RATE_PER_MIN", "60") or 60))
RATE_LIMIT_BURST = max(
    RATE_LIMIT_PER_MIN,
    int(os.environ.get("FM_ADMIN_RATE_BURST", str(RATE_LIMIT_PER_MIN * 2)) or (RATE_LIMIT_PER_MIN * 2)),
)
RATE_BUCKETS: dict[str, dict] = {}
RATE_LOCK = threading.RLock()
RATE_BUCKET_MAX_KEYS = 500
RATE_LIMITED_TOTAL = {"count": 0}
# v4：慢接口日志阈值（>5s 记 error，进 /api/errors/stats；SSE/CSV 流式接口不计）
SLOW_REQUEST_MS = float(os.environ.get("FM_ADMIN_SLOW_MS", "5000") or 5000)
SLOW_PATH_SKIP = ("logs/stream", "export/", "selftest")
COLLECTIONS = {"groups", "triggers", "personas", "models"}
VERSION_LIMIT = 100
ERROR_LIMIT = 300
DOMAIN_READS = {
    "groups": "/groups",
    # v3: recent-messages 不再转发 domain（domain 没有 /recent_messages 路由，历史 404）；
    # do_GET 里改为直接查 bot sqlite 的 chat_log（数据更真实、也避免 503）。
    "library": "/library/search",
    "contests": "/contest/search",
    "scores": "/scores",
    "stats": "/stats",
    "archive": "/archive/status",
}


def password_hash(salt: str, password: str) -> str:
    return hashlib.sha256((salt + password).encode("utf-8")).hexdigest()


def auth_default() -> dict:
    password = secrets.token_urlsafe(12)[:16]
    salt = secrets.token_hex(16)
    value = {
        "admin_username": "admin",
        "admin_password_hash": password_hash(salt, password),
        "salt": salt,
        "tokens": [],
    }
    AUTH_PATH.parent.mkdir(parents=True, exist_ok=True)
    AUTH_PATH.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        AUTH_PATH.chmod(0o600)
    except OSError:
        pass
    print(f"[INIT] 管理员初始密码：{password}", flush=True)
    return value


def read_auth() -> dict:
    with LOCK:
        try:
            value = json.loads(AUTH_PATH.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            value = auth_default()
        if not isinstance(value, dict):
            value = auth_default()
        value.setdefault("admin_username", "admin")
        value.setdefault("tokens", [])
        try:
            AUTH_PATH.chmod(0o600)
        except OSError:
            pass
        return value


def write_auth(value: dict) -> None:
    with LOCK:
        AUTH_PATH.parent.mkdir(parents=True, exist_ok=True)
        temporary = AUTH_PATH.with_suffix(AUTH_PATH.suffix + ".tmp")
        temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(AUTH_PATH)
        try:
            AUTH_PATH.chmod(0o600)
        except OSError:
            pass


def client_ip(handler: BaseHTTPRequestHandler) -> str:
    return str(handler.client_address[0]) if handler.client_address else "unknown"


def login_locked(ip: str) -> bool:
    now = time.time()
    attempts = [at for at in LOGIN_FAILURES.get(ip, []) if now - at < LOGIN_LOCKOUT_SECONDS]
    LOGIN_FAILURES[ip] = attempts
    return len(attempts) >= LOGIN_LOCKOUT_AFTER


def login_failed(ip: str) -> None:
    now = time.time()
    LOGIN_FAILURES[ip] = [at for at in LOGIN_FAILURES.get(ip, []) if now - at < LOGIN_LOCKOUT_SECONDS] + [now]


def clear_login_failures(ip: str) -> None:
    LOGIN_FAILURES.pop(ip, None)


# ══ v4：限流（令牌桶，按 session id / IP）════════════════════════════
def rate_limit_config() -> dict:
    return {
        "per_min": RATE_LIMIT_PER_MIN,
        "burst": RATE_LIMIT_BURST,
        "slow_ms": SLOW_REQUEST_MS,
        "bucket_keys": len(RATE_BUCKETS),
        "key_max": RATE_BUCKET_MAX_KEYS,
        "limited_total": int(RATE_LIMITED_TOTAL.get("count") or 0),
        "env": {"FM_ADMIN_RATE_PER_MIN": os.environ.get("FM_ADMIN_RATE_PER_MIN"),
                "FM_ADMIN_RATE_BURST": os.environ.get("FM_ADMIN_RATE_BURST"),
                "FM_ADMIN_SLOW_MS": os.environ.get("FM_ADMIN_SLOW_MS")},
        "note": "每个登录 session 平均 60 次/分钟（突发 120 个令牌），超出返回 429 + Retry-After；"
                "自检内部探针带 X-FM-Selftest: 1 头免计数。",
    }


def rate_limit_check(key: str, cost: float = 1.0) -> tuple[bool, int, int]:
    """令牌桶：返回 (是否放行, 建议重试秒数, 剩余令牌)。"""
    now = time.time()
    rate = RATE_LIMIT_PER_MIN / 60.0
    with RATE_LOCK:
        bucket = RATE_BUCKETS.get(key)
        if bucket is None:
            if len(RATE_BUCKETS) >= RATE_BUCKET_MAX_KEYS:
                # 简单清理：丢掉两个小时没动过的桶
                stale = [name for name, item in RATE_BUCKETS.items()
                         if now - float(item.get("at") or 0) > 7200]
                for name in stale:
                    RATE_BUCKETS.pop(name, None)
                if len(RATE_BUCKETS) >= RATE_BUCKET_MAX_KEYS:
                    RATE_BUCKETS.clear()
            bucket = {"tokens": float(RATE_LIMIT_BURST), "at": now}
            RATE_BUCKETS[key] = bucket
        elapsed = max(0.0, now - float(bucket.get("at") or now))
        bucket["tokens"] = min(float(RATE_LIMIT_BURST), float(bucket.get("tokens") or 0.0) + elapsed * rate)
        bucket["at"] = now
        if bucket["tokens"] >= cost:
            bucket["tokens"] -= cost
            return True, 0, int(bucket["tokens"])
        needed = (cost - float(bucket["tokens"])) / rate
        RATE_LIMITED_TOTAL["count"] = int(RATE_LIMITED_TOTAL.get("count") or 0) + 1
        return False, max(1, int(needed + 0.999)), 0


def rate_limit_key_for(session: dict | None, handler: BaseHTTPRequestHandler) -> str:
    if session and session.get("session_id"):
        return "session:" + str(session["session_id"])
    if session and session.get("username"):
        return "user:" + str(session.get("username"))
    return "ip:" + client_ip(handler)


def kick_admin_session(ident: object, current: dict | None = None, allow_self: bool = False) -> dict:
    """DELETE /api/v2/sessions/{id}：踢掉一个后台登录会话。

    id 支持三种写法：完整 session id、GET /api/v2/sessions 返回的脱敏形式
    （abcdef…wxyz，中间是 U+2026）、或前后缀片段。默认不能踢自己（?self=1 放开）。
    """
    text = str(ident or "").strip()
    if not text:
        raise ValueError("缺少 session id（用 GET /api/v2/sessions 的 session_id，脱敏值也行）")
    current_id = str((current or {}).get("session_id") or "")
    plain = text.replace("\u2026", "...")

    def matches(session_id: str) -> bool:
        if text in (session_id, _mask_session_id(session_id)):
            return True
        if "..." in plain:
            prefix, _, suffix = plain.partition("...")
            return bool(prefix) and session_id.startswith(prefix) and (not suffix or session_id.endswith(suffix))
        if len(text) >= 8 and (session_id.startswith(text) or session_id.endswith(text)):
            return True
        return False

    with LOCK:
        candidates = list(SESSIONS.keys())
    matched = [session_id for session_id in candidates if matches(session_id)]
    kicked: list[dict] = []
    skipped: list[dict] = []
    with LOCK:
        for session_id in matched:
            if session_id == current_id and not allow_self:
                skipped.append({"session_id": _mask_session_id(session_id), "reason": "这是当前会话"})
                continue
            session = SESSIONS.pop(session_id, None)
            if session is None:
                continue
            kicked.append({
                "session_id": _mask_session_id(session_id),
                "username": str(session.get("username") or ""),
                "is_admin": bool(session.get("is_admin")),
                "login_at_text": time.strftime("%Y-%m-%d %H:%M:%S",
                                               time.localtime(float(session.get("login_time") or 0)))
                if session.get("login_time") else "",
            })
        remaining = len(SESSIONS)
        if kicked:
            _save_sessions()
    return {
        "requested": text if len(text) <= 40 else text[:40],
        "matched": len(matched),
        "kicked": kicked,
        "count": len(kicked),
        "skipped": skipped,
        "remaining": remaining,
        "note": "被踢的会话立即失效（cookie 仍在浏览器里但服务端已删）。可用 ?self=1 强制踢当前会话。",
    }


def _load_sessions() -> dict[str, dict]:
    now = time.time()
    try:
        raw = json.loads(SESSIONS_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return {}
    if not isinstance(raw, dict):
        return {}
    out: dict[str, dict] = {}
    for sid, sess in raw.items():
        if not isinstance(sid, str) or not isinstance(sess, dict) or sid.startswith("selftest-"):
            continue
        if now - float(sess.get("login_time") or 0) < SESSION_TTL:
            out[sid] = sess
    return out


def _save_sessions() -> None:
    now = time.time()
    with LOCK:
        clean = {
            sid: sess
            for sid, sess in SESSIONS.items()
            if isinstance(sid, str) and isinstance(sess, dict)
            and not sid.startswith("selftest-")
            and now - float(sess.get("login_time") or 0) < SESSION_TTL
        }
        try:
            SESSIONS_PATH.parent.mkdir(parents=True, exist_ok=True)
            tmp = SESSIONS_PATH.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(clean, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(SESSIONS_PATH)
            try:
                SESSIONS_PATH.chmod(0o600)
            except OSError:
                pass
        except OSError:
            pass


SESSIONS.update(_load_sessions())


def session_from_request(handler: BaseHTTPRequestHandler) -> dict | None:
    raw = handler.headers.get("Cookie", "")
    cookies = {}
    for part in raw.split(";"):
        if "=" in part:
            key, value = part.strip().split("=", 1)
            cookies[key] = value
    session_id = cookies.get("fm_session", "")
    with LOCK:
        session = SESSIONS.get(session_id)
        if not session:
            return None
        if time.time() - float(session.get("login_time", 0)) >= SESSION_TTL:
            SESSIONS.pop(session_id, None)
            _save_sessions()
            return None
        return {**session, "session_id": session_id}


def masked_token(token: dict) -> dict:
    value = str(token.get("value", ""))
    return {**token, "value": f"{value[:4]}...{value[-4:]}" if len(value) >= 8 else "********", "token": None}


_ONEBOT_GROUPS_CACHE: dict[str, Any] = {"ts": 0.0, "data": {}}
_ONEBOT_FRIENDS_CACHE: dict[str, Any] = {"ts": 0.0, "data": {}}


def _onebot_ws_call(action: str, params: dict | None = None, timeout: float = 6.0) -> dict:
    import websocket
    with open("/runtime/config.toml", "rb") as _fh:
        _cfg = tomllib.load(_fh)
    _qq = (_cfg.get("driver") or {}).get("qq") or {}
    _host = str(_qq.get("host") or "fm-snowluma")
    _port = int(_qq.get("port") or 3001)
    _path = str(_qq.get("path") or "/")
    _tok = str(_qq.get("token") or "")
    _hdr = [f"Authorization: Bearer {_tok}"] if _tok else []
    _echo = "fm-ob-" + secrets.token_hex(6)
    endpoint = os.environ.get("FM_ADMIN_ONEBOT_WS_URL") or f"ws://{_host}:{_port}{_path}"
    _ws = websocket.create_connection(endpoint, header=_hdr, timeout=timeout)
    try:
        _ws.send(json.dumps({"action": action, "params": params or {}, "echo": _echo}, ensure_ascii=False))
        _deadline = time.time() + timeout
        while time.time() < _deadline:
            _msg = json.loads(_ws.recv())
            if isinstance(_msg, dict) and _msg.get("echo") == _echo:
                return _msg
    finally:
        _ws.close()
    return {}


def _onebot_group_map(force: bool = False) -> dict[str, dict]:
    now = time.time()
    if not force and _ONEBOT_GROUPS_CACHE["data"] and now - _ONEBOT_GROUPS_CACHE["ts"] < 300.0:
        return _ONEBOT_GROUPS_CACHE["data"]
    try:
        res = _onebot_ws_call("get_group_list", {}, timeout=5.0)
        if res.get("status") == "ok" and isinstance(res.get("data"), list):
            out = {}
            for g in res["data"]:
                if isinstance(g, dict) and g.get("group_id") is not None:
                    out[str(g["group_id"])] = {
                        "group_name": str(g.get("group_name") or ""),
                        "member_count": int(g.get("member_count") or 0),
                        "max_member_count": int(g.get("max_member_count") or 0),
                    }
            _ONEBOT_GROUPS_CACHE["data"] = out
            _ONEBOT_GROUPS_CACHE["ts"] = now
            return out
    except Exception:
        pass
    return _ONEBOT_GROUPS_CACHE["data"]


def _matrix_leave_room(room_id: str) -> tuple[bool, str]:
    from urllib.parse import quote
    with open("/runtime/config.toml", "rb") as _fh:
        _cfg = tomllib.load(_fh)
    _mx = (_cfg.get("driver") or {}).get("matrix") or {}
    _hs = str(_mx.get("homeserver") or "").rstrip("/")
    _user = str(_mx.get("login_user") or "")
    _pwd = str(_mx.get("login_password") or "")
    if not (_hs and _user and _pwd):
        return False, "Matrix 配置不完整"
    login_body = json.dumps({"type": "m.login.password", "identifier": {"type": "m.id.user", "user": _user}, "password": _pwd}).encode("utf-8")
    req1 = Request(f"{_hs}/_matrix/client/v3/login", data=login_body, headers={"Content-Type": "application/json"}, method="POST")
    with urlopen(req1, timeout=10.0) as r1:
        tok = json.loads(r1.read().decode("utf-8")).get("access_token") or ""
    if not tok:
        return False, "Matrix 登录未返回 token"
    req2 = Request(f"{_hs}/_matrix/client/v3/rooms/{quote(room_id, safe='')}/leave", data=b"{}",
                   headers={"Content-Type": "application/json", "Authorization": f"Bearer {tok}"}, method="POST")
    with urlopen(req2, timeout=10.0) as r2:
        _ = r2.read()
    return True, "已退出 Matrix 房间"


def _onebot_friend_map(force: bool = False) -> dict[str, dict]:
    now = time.time()
    if not force and _ONEBOT_FRIENDS_CACHE["data"] and now - _ONEBOT_FRIENDS_CACHE["ts"] < 300.0:
        return _ONEBOT_FRIENDS_CACHE["data"]
    try:
        res = _onebot_ws_call("get_friend_list", {}, timeout=5.0)
        if res.get("status") == "ok" and isinstance(res.get("data"), list):
            out = {}
            for f in res["data"]:
                if isinstance(f, dict) and f.get("user_id") is not None:
                    uid = str(f["user_id"])
                    if uid in {os.environ.get("FM_BOT_QQ", "1000000000"), "66600000"}:
                        continue
                    out[uid] = {
                        "nickname": str(f.get("nickname") or ""),
                        "remark": str(f.get("remark") or ""),
                    }
            _ONEBOT_FRIENDS_CACHE["data"] = out
            _ONEBOT_FRIENDS_CACHE["ts"] = now
            return out
    except Exception:
        pass
    return _ONEBOT_FRIENDS_CACHE["data"]


_PRIVATE_STATS_FALLBACK_CACHE: dict = {"ts": 0.0, "data": None}


def _private_chat_stats() -> dict[str, dict]:
    fb = _fmbot_req("GET", "/v1/admin/groups/counts")
    if isinstance(fb.get("private_stats"), dict):
        return {str(k): dict(v) for k, v in fb["private_stats"].items()}
    # 回退全表 GROUP BY 缓存 30 秒，免得 groups 页每请求扫一遍 chat_log。
    if _PRIVATE_STATS_FALLBACK_CACHE["data"] is not None and \
            time.time() - float(_PRIVATE_STATS_FALLBACK_CACHE["ts"] or 0) < 30.0:
        return {str(k): dict(v) for k, v in _PRIVATE_STATS_FALLBACK_CACHE["data"].items()}
    out: dict[str, dict] = {}
    try:
        import sqlite3
        db = os.environ.get("FM_BOT_DB", "/runtime/cosmobot.sqlite3")
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=2.0)
        try:
            sql = "SELECT chat_id, platform_key, COUNT(*) FROM chat_log WHERE kind_key='ChatPrivate' AND chat_id IS NOT NULL GROUP BY chat_id, platform_key"
            for cid, plat, cnt in conn.execute(sql):
                if cid is not None:
                    out[str(cid)] = {"platform": str(plat or ""), "messages": int(cnt or 0)}
        finally:
            conn.close()
        _PRIVATE_STATS_FALLBACK_CACHE.update(ts=time.time(), data=dict(out))
    except Exception:
        pass
    return out


def _private_chat_ids() -> set[str]:
    return set(_private_chat_stats().keys())


# state 文件读写：报错/审计先记内存、异步合并落盘。
# 以前每条 record_error 都在全局 LOCK 内全量读+解析+序列化+写 400KB+ 的 state，
# 慢接口/报错一多就把所有拿 LOCK 的请求串行堵住。现在：
# - recent_errors / audit 以内存列表为准（首次从文件载入），record_* 只在锁内 append；
# - 落盘由定时器合并（1.5s 内多条只写一次），全量读/写在后台线程做，不占全局 LOCK；
# - read_state/write_state 都把内存里的 errors/audit 合并进去，读者立刻能看到新记录，
#   其它写路径也不会把还没落盘的记录冲掉；
# - 文件替换走专用锁 + 唯一临时文件，原子 replace，读者不拿锁也能读到完整文件。
_STATE_FILE_LOCK = threading.Lock()
_STATE_MEM: dict[str, list | None] = {"recent_errors": None, "audit": None}
_STATE_FLUSH_TIMER: threading.Timer | None = None
_STATE_FLUSH_DELAY = 1.5
AUDIT_LIMIT = 200


def _read_state_file() -> dict:
    if not STATE_PATH.exists():
        return {"groups": {}, "triggers": {}, "personas": {}, "models": {}, "audit": [], "config_versions": [], "recent_errors": [], "hidden_chats": [], "pinned_chats": [], "muted_chats": [], "unmuted_chats": []}
    try:
        value = json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        value = {}
    if not isinstance(value, dict):
        value = {}
    return {
        **{name: value.get(name, {}) for name in COLLECTIONS},
        "audit": value.get("audit", [])[-AUDIT_LIMIT:],
        "config_versions": value.get("config_versions", [])[-VERSION_LIMIT:],
        "recent_errors": value.get("recent_errors", [])[-ERROR_LIMIT:],
        "hidden_chats": [str(x) for x in (value.get("hidden_chats") or [])],
        "pinned_chats": [str(x) for x in (value.get("pinned_chats") or [])],
        "muted_chats": [str(x) for x in (value.get("muted_chats") or [])],
        # 默认免打扰：未设置=免打扰，仅手动取消的记入 unmuted_chats 例外
        "unmuted_chats": [str(x) for x in (value.get("unmuted_chats") or [])],
    }


def _state_mem_ensure() -> None:
    """首次把文件里的 errors/audit 载入内存（调用方须持有 LOCK）。"""
    if _STATE_MEM["recent_errors"] is not None:
        return
    state = _read_state_file()
    _STATE_MEM["recent_errors"] = list(state.get("recent_errors") or [])
    _STATE_MEM["audit"] = list(state.get("audit") or [])


def _state_apply_mem(state: dict) -> dict:
    with LOCK:
        if _STATE_MEM["recent_errors"] is not None:
            state["recent_errors"] = list(_STATE_MEM["recent_errors"] or [])
            state["audit"] = list(_STATE_MEM["audit"] or [])
    return state


def read_state() -> dict:
    # 原子 replace 保证读到的要么是旧文件要么是新文件，不需要在全局锁内全量解析。
    return _state_apply_mem(_read_state_file())


def _write_state_text(text: str) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    temporary = STATE_PATH.with_suffix(STATE_PATH.suffix + f".tmp-{threading.get_ident()}")
    temporary.write_text(text, encoding="utf-8")
    temporary.replace(STATE_PATH)


def write_state(state: dict) -> None:
    _state_apply_mem(state)
    text = json.dumps(state, ensure_ascii=False, indent=2)
    with _STATE_FILE_LOCK:
        _write_state_text(text)


def _flush_state_mem() -> None:
    """后台合并落盘：文件锁内重读最新文件再合并内存记录，避免冲掉并发的其它字段更新。"""
    global _STATE_FLUSH_TIMER
    with LOCK:
        _STATE_FLUSH_TIMER = None
    try:
        with _STATE_FILE_LOCK:
            state = _state_apply_mem(_read_state_file())
            _write_state_text(json.dumps(state, ensure_ascii=False, indent=2))
    except Exception:
        pass  # 落盘失败不影响请求；内存里还在，下次 record_* 会再排一次


def _schedule_state_flush() -> None:
    """调用方须持有 LOCK；已有待落盘定时器就不重复排（合并写）。"""
    global _STATE_FLUSH_TIMER
    if _STATE_FLUSH_TIMER is not None:
        return
    timer = threading.Timer(_STATE_FLUSH_DELAY, _flush_state_mem)
    timer.daemon = True
    _STATE_FLUSH_TIMER = timer
    timer.start()


def sanitize_error(message: object) -> str:
    """Keep telemetry useful without persisting credentials from a failed call."""
    text = re.sub(
        r"(?i)(Bearer\s+|api[_-]?key\s*=|token\s*=|password\s*=)[^\s&;,)\]}]+",
        r"\1[redacted]",
        str(message),
    )
    return text[:500]


def _is_legacy_rpc_disabled(item: object) -> bool:
    return isinstance(item, dict) and item.get("component") == "rpc" and str(item.get("error") or "") == "Cosmobot RPC 未启用。"


def record_error(component: str, error: object, actor: str = "system", path: str | None = None) -> None:
    if component == "rpc" and str(error) == "Cosmobot RPC 未启用。":
        return
    item = {
        "component": component,
        "error": sanitize_error(error),
        "actor": actor[:80] or "system",
        "at": time.time(),
    }
    if path:
        item["path"] = path
    with LOCK:
        _state_mem_ensure()
        errors = _STATE_MEM["recent_errors"] or []
        errors.append(item)
        if component == "slow":
            _slow = [x for x in errors if x.get("component") == "slow"]
            if len(_slow) > 200:
                _drop = set(id(x) for x in _slow[:len(_slow)-200])
                errors = [x for x in errors if id(x) not in _drop]
        _STATE_MEM["recent_errors"] = errors[-ERROR_LIMIT:]
        _schedule_state_flush()



# ── 通知已读指纹 / 额度告警阈值（服务端持久化，跨浏览器生效）──────────────
# 独立文件而非 state：read_state() 只保留已知键，塞进 state 会被其它写路径丢掉。
NOTIFY_READ_PATH = STATE_PATH.parent / "notify-read.json"
QUOTA_ALERT_PATH = STATE_PATH.parent / "quota-alert.json"
QUOTA_ALERT_DEFAULT = {"warn_pct": 60, "danger_pct": 20}


def _admin_json_load(path: Path, default):
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return default
    return value if isinstance(value, type(default)) else default


def _admin_json_save(path: Path, value) -> None:
    with LOCK:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(path.suffix + ".tmp")
        temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(path)
        try:
            path.chmod(0o600)
        except OSError:
            pass


def quota_alert_config() -> dict:
    """额度告警阈值（剩余百分比）：低于 warn 告警、低于 danger 危险。默认 60/20 与旧写死一致。"""
    raw = _admin_json_load(QUOTA_ALERT_PATH, {})
    out = dict(QUOTA_ALERT_DEFAULT)
    for key in out:
        try:
            out[key] = max(1, min(99, int(round(float(raw.get(key))))))
        except (TypeError, ValueError):
            pass
    if out["danger_pct"] >= out["warn_pct"]:
        out["danger_pct"] = max(1, out["warn_pct"] - 1)
    return out


def quota_alert_save(patch: dict) -> dict:
    cur = quota_alert_config()
    for key in ("warn_pct", "danger_pct"):
        if key in patch:
            try:
                cur[key] = max(1, min(99, int(round(float(patch[key])))))
            except (TypeError, ValueError):
                raise ValueError(f"{key} 必须是 1-99 的数字")
    if cur["danger_pct"] >= cur["warn_pct"]:
        raise ValueError("危险阈值必须小于告警阈值")
    _admin_json_save(QUOTA_ALERT_PATH, cur)
    _QUOTA_CACHE.update(ts=0.0, data=None)  # 热生效：清 60s 额度缓存，下一次采集按新阈值标 status
    return cur


def notify_read_load() -> dict:
    raw = _admin_json_load(NOTIFY_READ_PATH, {})
    return {str(k)[:80]: str(v)[:500] for k, v in list(raw.items())[:100]}


def notify_read_save(patch: dict) -> dict:
    cur = notify_read_load()
    for k, v in list(patch.items())[:100]:
        key = str(k)[:80].strip()
        if key:
            cur[key] = str(v)[:500]
    cur = dict(list(cur.items())[-100:])
    _admin_json_save(NOTIFY_READ_PATH, cur)
    return cur


# ── 后台自发消息落盘 ─────────────────────────────────────────────
# 以 FM 身份经 OneBot 直发时，bot 不会把自己的消息回写归档，
# 刷新后就看不到。这里在发送成功后落盘到 /data，并在消息接口合并回显。
ADMIN_SENT_PATH = STATE_PATH.parent / "admin-sent-messages.json"
FM_SELF_ID = "3471095459"


def _parse_ts(value: object) -> float:
    try:
        return datetime.fromisoformat(str(value or "").replace("Z", "+00:00")).timestamp()
    except Exception:
        return 0.0


def _admin_sent_load() -> list[dict]:
    try:
        value = json.loads(ADMIN_SENT_PATH.read_text(encoding="utf-8"))
        return value if isinstance(value, list) else []
    except Exception:
        return []


def _admin_sent_record(chat_id: str, kind: str, text: str, result: object) -> dict:
    now = time.time()
    message_id = ""
    if isinstance(result, dict) and isinstance(result.get("data"), dict):
        message_id = str(result["data"].get("message_id") or "")
    row = {
        "id": f"admin-sent-{int(now * 1000)}-{secrets.token_hex(3)}",
        "platform_key": "PlatformQQ",
        "kind_key": "ChatPrivate" if kind == "private" else "ChatGroup",
        "chat_id": str(chat_id),
        "sender_id": FM_SELF_ID,
        "sender_username": "FM",
        "source": "admin_direct",
        "sent_by": "owner_admin",
        "message_id": message_id,
        "is_bot": 1,
        "body_text": text,
        "recorded_at": datetime.utcfromtimestamp(now).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "image_urls": "[]",
        "images": [],
    }
    with LOCK:
        rows = _admin_sent_load()
        rows.append(row)
        rows = rows[-500:]
        ADMIN_SENT_PATH.parent.mkdir(parents=True, exist_ok=True)
        temporary = ADMIN_SENT_PATH.with_suffix(ADMIN_SENT_PATH.suffix + ".tmp")
        temporary.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
        temporary.replace(ADMIN_SENT_PATH)
        try:
            ADMIN_SENT_PATH.chmod(0o600)
        except OSError:
            pass
    return row


def _merge_admin_sent(data: dict, chat: str, query: str, limit: int, offset: int,
                      has_images: bool) -> dict:
    """把后台自发消息合并进消息列表（仅第一页；与服务端回显按文本+时间去重）。"""
    if not chat or has_images or offset > 0 or not isinstance(data, dict):
        return data
    rows = data.get("rows")
    if not isinstance(rows, list):
        return data
    chat_key = str(chat).split(":")[-1]
    candidates = []
    for row in _admin_sent_load():
        stored = str(row.get("chat_id") or "")
        if stored != str(chat) and not (":" in stored and stored.split(":")[-1] == chat_key):
            continue
        if query and query.lower() not in str(row.get("body_text") or "").lower():
            continue
        sent_at = _parse_ts(row.get("recorded_at"))
        echoed = any(
            (bool(r.get("is_bot")) or str(r.get("sender_id") or "") == FM_SELF_ID)
            and str(r.get("body_text") or "").strip() == str(row.get("body_text") or "").strip()
            and abs(_parse_ts(r.get("recorded_at")) - sent_at) <= 600
            for r in rows if isinstance(r, dict)
        )
        if not echoed:
            candidates.append({**row, "chat_id": str(chat)})
    if not candidates:
        return data
    merged = sorted(rows + candidates,
                    key=lambda r: _parse_ts(r.get("recorded_at")), reverse=True)
    data = dict(data)
    data["rows"] = merged[:max(1, limit)]
    data["count"] = len(data["rows"])
    if isinstance(data.get("total"), int):
        data["total"] = data["total"] + len(candidates)
    return data

# ── 聊天增强（引用/@/图片/语音字段、组合筛选、上下文、主人解析）──
def _enrich_message_rows(data: dict) -> dict:
    if not isinstance(data, dict) or not isinstance(data.get("rows"), list):
        return data
    for row in data["rows"]:
        if not isinstance(row, dict):
            continue
        body = str(row.get("body_text") or "")
        audio = ""
        for key in ("audio_url", "record_url", "voice_url", "audio", "record"):
            v = row.get(key)
            if isinstance(v, str) and v.startswith(("http://", "https://", "/")):
                audio = v; break
            if isinstance(v, dict) and isinstance(v.get("url"), str):
                audio = v["url"]; break
        if not audio:
            m = re.search(r"\[CQ:record,[^\]]*?url=([^,\]]+)", body) or re.search(r"\[CQ:record,[^\]]*?file=(https?://[^,\]]+)", body)
            if m and m.group(1).startswith(("http://", "https://")):
                audio = m.group(1).replace("&amp;", "&")
        row["audio_url"] = audio
        row["is_voice"] = bool(audio or "[CQ:record" in body or "语音" in str(row.get("kind_key") or ""))
        m = re.search(r"\[CQ:reply,id=([^,\]]+)", body)
        if m:
            row["reply_to"] = m.group(1)
        if row.get("reply_to_message_id") and not row.get("reply_to"):
            row["reply_to"] = str(row["reply_to_message_id"])
        recalled = any(row.get(k) for k in ("recalled", "is_recalled", "is_recall", "deleted", "is_deleted"))
        row["recalled"] = bool(recalled)
        if recalled and not row.get("recall_text"):
            row["recall_text"] = str(row.get("original_text") or body or "")
    return data


# ── 触发判定（与 fmbot 实际唤醒规则对齐）──────────────────────────────
# 对照 fmbot/fmbot/onebot.py _should_handle、chat_commands.py、typing_quick.py：
# @FM / 句首喊 FM 名字 / 每群触发词 / 引用回复 FM / 点赞 / 发文打字指令 /
# 存图取图与开关 / 复读与管理开关 / 任务进度与停止 / fix 虎码。
# 非确定性触发（humanlike 跟话、群聊 gate、跟风复读候选）依赖当时上下文与
# 模型判断，归档里无法复原，不纳入；复读开/关/状态等指令本身纳入。
_TRIG_CQ_AT_RE = re.compile(r"\[CQ:at,qq=([^,\]]*)(?:,[^\]]*)?\]")
_TRIG_CQ_OTHER_RE = re.compile(r"\[CQ:(?:image|reply|face|forward|record),[^\]]*\]")
_TRIG_NAME_RE = re.compile(r"^(?:@?(?:fm(?:bot)?))(?:$|[\s,:，：?!？！~～]|[^\x00-\x7f])", re.IGNORECASE)
_TRIG_LIKE_RE = re.compile(
    r"^(?:请|麻烦|帮忙|帮我|给我|给我也|能|可以)?(?:点个?|回个?|互|刷)?(?:名片)?赞(?:我|一下|一个|一哈|好吗)?(?:啊|呀|吧|呢|啦|嘛|哦|谢谢|感谢|plz|[!！~～?？。])*$",
    re.IGNORECASE)
_TRIG_RECALL = {"撤回", "撤回刚才", "撤回最近", "撤回最近消息", "撤回全部", "撤回所有",
                "撤回最近所有消息", "撤回最近全部消息", "撤回全部消息", "撤回所有消息"}
_TRIG_REPEAT_SWITCH = {"复读开", "复读开启", "开启复读", "打开复读", "跟风复读开",
                       "复读关", "复读关闭", "关闭复读", "关掉复读", "跟风复读关",
                       "复读状态", "跟风复读状态"}
_TRIG_SAVED_SWITCH = {"存图开", "存图开启", "开启存图", "打开存图",
                      "存图关", "存图关闭", "关闭存图", "关掉存图", "存图状态"}
_TRIG_SCORE_RE = re.compile(r"第\s*[A-Za-z0-9_-]{1,24}\s*段[\s\S]{0,240}?(?:速度|速)\s*[:：]?\s*[0-9]")
_TRIG_ARTICLE_RE = re.compile(r"(文来|发文|爆表|爆虐|淼|水|易|普|难|虐)([0-9]*)")
_TRIG_SINGLE_RE = re.compile(r"(前1500|[前中后黄玄地天王皇帝]500)([0-9]*)([顺乱]?)(?:击([0-9]+(?:\.[0-9]+)?))?(?:准([0-9]+(?:\.[0-9]+)?))?")
_TRIG_KEYWORD_BAD_RE = re.compile(r"[\s\[\]*/\\]|[\x00-\x1f\x7f]")
_TRIG_GROUP_NAMES = {
    "776227233": ("梦幻打字阁",), "1021522088": ("五笔修炼基地",), "151040026": ("帝隆",),
    "201323122": ("仓颉之友", "倉頡之友"), "391047371": ("092五笔",), "488748631": ("小鹤进修班",),
}
_TRIG_ALIASES = ("虎杯", "锦标赛", "极速杯", "极速联赛", "555", "晴分身", "777", "666",
                 "groupmatch", "赛文", "寒文")


_TRIG_HINT_RE = re.compile(
    r"fm|@|\[CQ:|赞|\.jpg|命名|存图|复读|撤回|上线|下线|任务进度|/status|fix|555|文来|发文|爆表|爆虐|"
    r"淼|水|易|普|难|虐|续|文库|小说|番茄|书单|书架|选书|下一章|下章|《|榜|谁最快|前三|前十|排名|排行|"
    r"曲线|成绩|段|500|虎杯|锦标赛|极速|晴分身|777|666|groupmatch|赛文|寒文|停止|停发|打到哪|读到哪|我打|我读",
    re.IGNORECASE)


def _trig_is_pure_like(text: str) -> bool:
    """onebot._is_pure_like_request 的归档版（入参已去掉 @某人 标记）。"""
    s = re.sub(r"\[CQ:[^\]]+\]", "", text or "")
    s = re.sub(r"^(?:@?(?:fm(?:bot)?))[,，:：\s]*", "", s.strip(), flags=re.IGNORECASE)
    s = re.sub(r"\s+", "", s)
    if not s or len(s) > 16:
        return False
    if s in ("赞我", "赞赞我", "求赞", "互赞", "回赞", "名片赞", "点赞", "点个赞",
             "给我点赞", "帮我点赞", "帮我赞", "赞一下"):
        return True
    return len(s) >= 2 and s not in ("赞啊", "赞哦") and bool(_TRIG_LIKE_RE.fullmatch(s))


def _trig_saved_image_command(text: str):
    """chat_commands.saved_image_command：返回 save/fetch/invalid/None。"""
    s = (text or "").strip()
    if not s:
        return None
    if s.startswith("命名"):
        keyword = s[len("命名"):].strip()
        ok = (keyword and len(keyword) <= 30 and ".jpg" not in keyword.casefold()
              and not _TRIG_KEYWORD_BAD_RE.search(keyword))
        return "save" if ok else "invalid"
    m = re.fullmatch(r"([^\s\[\]*/\\]+)\.jpg(?:\*(\d{1,3}))?", s, re.IGNORECASE)
    if m:
        keyword = m.group(1)
        if keyword and len(keyword) <= 30 and not _TRIG_KEYWORD_BAD_RE.search(keyword):
            return "fetch"
    return None


def _trig_novel_command(text: str, addressed: bool) -> bool:
    """typing_quick.novel_quick_command 的判定版。"""
    compact = re.sub(r"\s+", "", text)
    start = re.fullmatch(
        r"(?:打(?:番茄)?小说|(?:番茄)?小说(?:开始|开读|选书)|番茄(?:开读|选书))"
        r"\s*[：:]?\s*(?:《([^》]+)》|([^《》]+?))"
        r"(?:\s*(?:从)?第\s*(\d+)\s*章)?(?:\s*(?:每段)?\s*(\d+)\s*字)?", text)
    if not start and addressed:
        start = re.fullmatch(r"打\s*《([^》]+)》()(?:(?:从)?第\s*(\d+)\s*章)?(?:\s*(\d+)\s*字)?", text)
    if start:
        return True
    if re.fullmatch(r"(?:番茄|小说)(?:找书|搜书|搜索)(?:[：:\s]+)?(.+)", text):
        return True
    explicit = bool(re.match(r"^(?:番茄(?:小说)?|小说)", compact))
    if explicit:
        compact = re.sub(r"^(?:番茄(?:小说)?|小说)[：:]?", "", compact)
    if not (explicit or addressed):
        return False
    if re.fullmatch(r"(?:跳(?:到|转到|转)?|到)第?(\d+)章", compact):
        return True
    if re.fullmatch(r"(?:《([^》]+)》)?(?:统计|成绩统计|成绩|(?:这本书)?均速(?:多少)?)", compact):
        m = re.fullmatch(r"(?:《([^》]+)》)?(?:统计|成绩统计|成绩|(?:这本书)?均速(?:多少)?)", compact)
        if explicit or m.group(1) or "这本书" in compact:
            return True
    if compact in ("书单", "书架", "选书", "有哪些书", "有什么书", "有哪些小说") or (explicit and not compact):
        return True
    if compact in ("续读", "继续", "继续发", "继续小说") or (explicit and compact in ("续", "续发", "续段")):
        return True
    if compact in ("下一章", "下章", "从头发", "从开头发", "重发本章", "重新开始本章", "重新开始这一章"):
        return True
    if explicit and compact in ("停止", "停", "停发", "进度"):
        return True
    return compact in ("我打到哪了", "打到哪了", "我读到哪了", "读到哪了")


def _trig_typing_command(text: str, addressed: bool = False) -> bool:
    """typing_quick.typing_quick_command 的判定版（只判是否触发，不执行）。"""
    if _TRIG_SCORE_RE.search(text or ""):
        return True
    text = (text or "").strip()
    called = re.match(r"^@?fm(?:bot)?(?=$|[\s,，:：]|[^\x00-\x7f])", text, re.IGNORECASE)
    if called:
        addressed = True
        text = text[called.end():].lstrip(" ,，:：\t")
    compact = re.sub(r"\s+", "", text).casefold()
    # 未被叫到的长句只可能是成绩/短榜单/带日期榜单，快速放行避免全量扫描变慢
    if not addressed and len(compact) > 30 and "排行榜" not in compact \
            and not re.match(r"^(?:打(?:番茄)?小说|(?:番茄)?小说|番茄)", compact):
        return bool(re.fullmatch(
            r"(?:虎杯|锦标赛|极速杯|极速联赛|群赛文|555|666|777|晴分身|groupmatch)?"
            r"(?:谁最快|前三|前十|排行榜|成绩曲线)", compact))
    if _trig_novel_command(text, addressed):
        return True
    if compact in ("jb", "jbs", "jsb", "hb") and addressed:
        return True
    if compact == "555":
        return True
    if compact == "文库":
        return True
    if compact in ("续", "续发", "续段"):
        return True
    if compact == "停止发文" or (compact == "停" and addressed):
        return True
    if _TRIG_SINGLE_RE.fullmatch(compact):
        return True
    if _TRIG_ARTICLE_RE.fullmatch(compact):
        return True
    if compact in ("全部排行榜", "全部榜", "所有排行榜", "所有榜"):
        return True
    group = next((gid for gid, names in _TRIG_GROUP_NAMES.items()
                  if gid in compact or any(n in compact for n in names)), "")
    contest = next((a for a in _TRIG_ALIASES if a in compact), "") or ("999" if group else "")
    dated = re.search(r"(?<![0-9])([0-9]{4})[-年]([0-9]{1,2})[-月]([0-9]{1,2})(?:日)?(?![0-9])", text)
    if contest == "555" and dated and "排行榜" not in compact and "榜" not in compact:
        if addressed and re.fullmatch(r"(?:查|发|来)?[0-9年月日-]+的?555(?:赛文)?", compact):
            return True
    short_request = re.fullmatch(
        r"(?:虎杯|锦标赛|极速杯|极速联赛|群赛文|555|666|777|晴分身|groupmatch)?"
        r"(?:谁最快|前三|前十|排行榜|成绩曲线)", compact)
    dated_rank = bool(dated and contest and "排行榜" in compact)
    named_group_rank = bool(group and re.search(r"(?:谁最快|前三|前十|排行榜)$", compact))
    if not addressed and not (short_request or dated_rank or named_group_rank):
        return False
    if any(w in compact for w in ("曲线", "走势", "折线", "趋势")):
        if any(w in compact for w in ("为什么", "怎么", "多少", "吗", "?", "？", "明天", "后天", "下周", "未来")):
            return False
        if dated or any(w in compact for w in ("最好", "平均")):
            return False
        if "的" in compact and "我的" not in compact and not group \
                and not re.search(r"(?:qq[号:]?|选手[：:]?)\s*(\d{5,})", compact) \
                and not re.search(r"[「『“](.+?)[」』”]的", compact):
            return False
        if any(w in compact for w in ("键准", "准确率", "击键")):
            return True
        if contest or "成绩" in compact:
            return True
    if any(w in compact for w in ("谁最快", "谁第一", "前几", "前三", "前十", "排名", "排行", "榜")):
        if contest or compact in ("谁最快", "前三", "前十"):
            return True
    return False


def _trigger_reason(row: dict, trigger_words=(), bot_reply_ids=frozenset(),
                    saved_image_enabled: bool = True):
    """判定一条归档消息是否触发了 FM；触发返回原因标签，否则 None。

    row 至少含 body_text / mentions / reply_to_message_id / is_bot /
    sender_id / kind_key / image_urls（chat_log 行即可）。
    trigger_words 为该群当前每群触发词，bot_reply_ids 为该会话 FM
    自己消息的 message_id 集合（引用回复判定）。
    """
    if row.get("is_bot") or str(row.get("sender_id") or "") == FM_SELF_ID:
        return None
    body = str(row.get("body_text") or "")
    image_urls = str(row.get("image_urls") or "")
    has_images = bool(image_urls and image_urls != "[]")
    if str(row.get("kind_key") or "") in ("ChatPrivate", "ChatDirect"):
        # 私聊：fmbot 对已开通私聊的任何文本/图片都会处理
        return "private" if (body.strip() or has_images) else None
    # 快速预筛：无任何触发线索且未 @FM/引用 FM/无每群触发词的普通聊天直接放行
    if not trigger_words and FM_SELF_ID not in str(row.get("mentions") or "") \
            and str(row.get("reply_to_message_id") or "") not in bot_reply_ids \
            and not _TRIG_HINT_RE.search(body):
        return None
    mentions = re.findall(r"\d{5,}", str(row.get("mentions") or ""))
    mentions += [q for q in _TRIG_CQ_AT_RE.findall(body) if q.isdigit()]
    mentions = list(dict.fromkeys(mentions))
    clean_raw = _TRIG_CQ_OTHER_RE.sub("", body).strip()
    command_text = _TRIG_CQ_AT_RE.sub("", clean_raw)
    for qq in mentions:
        command_text = command_text.replace("@" + qq, " ")
    command_text = command_text.strip()
    compact = re.sub(r"\s+", "", command_text).casefold()
    # 管理/开关类指令（chat_commands.chat_command / saved_image_switch_command）
    if compact in ("fm上线", "fm下线"):
        return "admin_command"
    bare = re.sub(r"^@?fm[,，:：]?", "", compact)
    if bare in _TRIG_RECALL:
        return "admin_command"
    if bare in _TRIG_REPEAT_SWITCH:
        return "repeat_switch"
    if bare in _TRIG_SAVED_SWITCH:
        return "saved_image_switch"
    if command_text.strip().rstrip("。？！!?") in ("/status", "任务进度"):
        return "progress"
    # 存图/取图（本群关闭时 fmbot 完全不响应，连 @FM 也不进模型）
    saved = _trig_saved_image_command(command_text)
    if saved is not None:
        if not saved_image_enabled:
            return None
        if not (saved == "fetch" and has_images):
            return "saved_image"
    if command_text == "fix" or re.fullmatch(r"\*fix(?:\s+.+)?", command_text):
        return "fix_codes"
    # addressed：@FM / 句首喊名字 / 每群触发词 / 引用回复 FM
    at_fm = FM_SELF_ID in mentions or bool(re.search(r"(^|\s)@FM(?=$|[\s,:，：?!？！~～])", clean_raw, re.IGNORECASE))
    name_called = bool(_TRIG_NAME_RE.match(clean_raw))
    trigger_rest = None
    for prefix in sorted([w for w in trigger_words if w], key=len, reverse=True):
        m = re.match(re.escape(prefix) + (r"(?![A-Za-z0-9_])" if prefix[-1].isascii() and prefix[-1].isalnum() else ""),
                     command_text, re.IGNORECASE)
        if m:
            trigger_rest = command_text[m.end():].lstrip(" ,，:：\t")
            break
    reply_id = str(row.get("reply_to_message_id") or "")
    if not reply_id:
        m = re.search(r"\[CQ:reply,id=(-?\d+)\]", body)
        reply_id = m.group(1) if m else ""
    reply_fm = bool(reply_id and reply_id in bot_reply_ids)
    addressed = at_fm or name_called or trigger_rest is not None or reply_fm
    cleaned = command_text
    if _TRIG_NAME_RE.match(cleaned):
        cleaned = re.sub(r"^(?:@?(?:fm(?:bot)?))[,，:：\s]*", "", cleaned, count=1, flags=re.IGNORECASE).strip()
    if trigger_rest is not None:
        cleaned = trigger_rest
    if addressed and cleaned.strip().rstrip("。？！!?") in ("/status", "任务进度"):
        return "progress"
    # 点赞（赞我/求赞/帮我点个赞/赞@人；多目标时 fmbot 直接不处理）
    targets = [q for q in mentions if q != FM_SELF_ID]
    bare_like = cleaned == "赞"
    if bare_like or _trig_is_pure_like(command_text):
        if len(targets) > 1:
            return None
        if targets or addressed or not bare_like:
            return "like"
    # 发文/打字/赛文/小说等规则指令
    if addressed or not mentions or _TRIG_SCORE_RE.search(clean_raw):
        if _trig_typing_command(cleaned, addressed=addressed):
            return "typing"
    if addressed and re.sub(r"\s+", "", cleaned).casefold().rstrip("。！!") in (
            "停止当前任务", "停止agent", "停止任务", "停掉当前任务", "全部停止"):
        return "task_halt"
    if at_fm:
        return "at_fm"
    if reply_fm:
        return "reply_fm"
    if trigger_rest is not None:
        return "trigger_word"
    if name_called:
        return "name"
    return None


_TRIGGER_CFG_CACHE: dict = {}
_TRIGGER_CFG_LOCK = threading.Lock()
_TRIGGER_RESULT_CACHE: dict = {}


def _trigger_group_config(chat: str) -> tuple[list, bool]:
    """每群触发词 + 存图开关（经 fmbot behavior 接口现读，缓存 60 秒）。"""
    chat = str(chat or "")
    if not chat.isdigit():
        return [], True
    now = time.time()
    with _TRIGGER_CFG_LOCK:
        hit = _TRIGGER_CFG_CACHE.get(chat)
        if hit and now - hit[0] < 60:
            return hit[1], hit[2]
    words, saved_enabled = [], True
    try:
        import api_v2 as v2
        data = v2._fmbot_req("GET", "/v1/behavior/overview?group_id=" + chat, None, 6.0)
        group = data.get("group") if isinstance(data, dict) else None
        if isinstance(group, dict) and str(group.get("group_id")) == chat:
            words = [str(w) for w in (group.get("triggers") or []) if str(w).strip()]
            saved_enabled = group.get("saved_image_enabled", True) is not False
    except Exception:
        pass
    with _TRIGGER_CFG_LOCK:
        _TRIGGER_CFG_CACHE[chat] = (now, words, saved_enabled)
    return words, saved_enabled


def _messages_triggered(query, chat, sender, date_from, date_to, kind, has_images, limit, offset):
    """triggered=1：全量归档扫描 + _trigger_reason 筛选，返回总数与分页。"""
    import api_v2 as v2
    limit = max(1, min(200, int(limit or 30))); offset = max(0, int(offset or 0))
    cache_key = (str(query or ""), str(chat or ""), str(sender or ""), str(date_from or ""),
                 str(date_to or ""), str(kind or ""), bool(has_images))
    now = time.time()
    with _TRIGGER_CFG_LOCK:
        hit = _TRIGGER_RESULT_CACHE.get(cache_key)
        if hit and now - hit[0] < 120:
            all_rows = hit[1]
            page = [dict(r) for r in all_rows[offset:offset + limit]]
            return {"rows": page, "count": len(page), "total": len(all_rows),
                    "limit": limit, "offset": offset, "triggered": True}
    where = ["1=1"]; params: list = []
    if query:
        where.append("(body_text LIKE ? OR sender_username LIKE ? OR sender_id LIKE ?)")
        params += [f"%{query}%"] * 3
    if chat:
        where.append("chat_id = ?"); params.append(str(chat))
    if sender:
        where.append("(sender_id = ? OR sender_username LIKE ?)")
        params += [str(sender), f"%{sender}%"]
    if kind == "private":
        where.append("kind_key IN ('ChatPrivate','ChatDirect')")
    elif kind == "group":
        where.append("kind_key NOT IN ('ChatPrivate','ChatDirect')")
    for val, op, add_day in ((date_from, ">=", 0), (date_to, "<", 1)):
        if val and re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(val)):
            try:
                dt = datetime.strptime(str(val), "%Y-%m-%d") + timedelta(days=add_day, hours=-8)
                where.append(f"recorded_at {op} ?")
                params.append(dt.strftime("%Y-%m-%d %H:%M:%S"))
            except ValueError:
                pass
    if has_images:
        where.append("image_urls IS NOT NULL AND image_urls != '' AND image_urls != '[]'")
    w = " WHERE " + " AND ".join(where)
    cols = ("id, platform_key, kind_key, chat_id, sender_id, sender_username, message_id, "
            "reply_to_message_id, mentions, is_bot, body_text, recorded_at, image_urls")
    rows = []
    if chat and not (query or sender or date_from or date_to):
        # 直查的旧归档库停在 12-08（新群/新消息全缺，只看触发恒 0）；
        # 改查 fmbot 实时归档 room_logs（只读挂载 /fmbot-data），分页拉取太慢不用。
        try:
            import sqlite3 as _sq
            conv_keys = [f"qq_group_{chat}", f"qq_priv_{chat}", f"mx_room_{chat}", str(chat)]
            conn = _sq.connect("file:/fmbot-data/fmbot.db?mode=ro&immutable=1", uri=True, timeout=5)
            conn.row_factory = _sq.Row
            try:
                marks = ",".join("?" * len(conv_keys))
                sql = (f"SELECT id, conv_key, sender_id, sender_name, content, created_at, image_urls "
                       f"FROM room_logs WHERE conv_key IN ({marks})")
                params_live: list = list(conv_keys)
                if has_images:
                    sql += " AND image_urls IS NOT NULL AND image_urls != '' AND image_urls != '[]'"
                sql += " ORDER BY id DESC"
                for r in conn.execute(sql, params_live):
                    ck = str(r["conv_key"] or "")
                    is_priv = ck.startswith("qq_priv_")
                    rows.append({
                        "id": r["id"], "platform_key": "PlatformQQ",
                        "kind_key": "ChatPrivate" if is_priv else "ChatGroup",
                        "chat_id": str(chat), "sender_id": str(r["sender_id"] or ""),
                        "sender_username": r["sender_name"] or "",
                        "message_id": "", "reply_to_message_id": "", "mentions": "",
                        "is_bot": 1 if str(r["sender_id"] or "") == FM_SELF_ID else 0,
                        "body_text": r["content"] or "",
                        "recorded_at": datetime.fromtimestamp(
                            float(r["created_at"] or 0),
                            tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S+0000"),
                        "image_urls": r["image_urls"] or "[]",
                    })
            finally:
                conn.close()
        except Exception:
            rows = []
    if not rows:
        rows = v2._query(f"SELECT {cols} FROM chat_log" + w + " ORDER BY id DESC", tuple(params))
    # 引用回复 FM：该会话（或全量）FM 自己消息的 message_id 集合
    bot_where = "(is_bot = 1 OR sender_id = ?)"
    bot_params: list = [FM_SELF_ID]
    if chat:
        bot_where += " AND chat_id = ?"; bot_params.append(str(chat))
    bot_ids: dict[str, set] = {}
    for r in v2._query(f"SELECT chat_id, message_id FROM chat_log WHERE {bot_where} "
                       "AND message_id IS NOT NULL AND message_id != ''", tuple(bot_params)):
        bot_ids.setdefault(str(r.get("chat_id")), set()).add(str(r.get("message_id")))
    cfg_cache: dict[str, tuple[list, bool]] = {}
    triggered_rows = []
    _markers = ("fm", "赞", "文", "赛", "555", "命名", ".jpg", "@", "fix", "速度", "停止", "存图", "开启", "关闭")
    for row in rows:
        _body_l = str(row.get("body_text") or "").lower()
        if str(row.get("kind_key") or "") not in ("ChatPrivate", "ChatDirect") and not any(m in _body_l for m in _markers):
            continue
        cid = str(row.get("chat_id") or "")
        if str(row.get("kind_key") or "") in ("ChatPrivate", "ChatDirect"):
            words, saved_enabled = [], True
        else:
            if cid not in cfg_cache:
                cfg_cache[cid] = _trigger_group_config(cid)
            words, saved_enabled = cfg_cache[cid]
        reason = _trigger_reason(row, words, bot_ids.get(cid, frozenset()), saved_enabled)
        if reason:
            row = dict(row)
            row["trigger_reason"] = reason
            try:
                row["images"] = v2._parse_image_urls(row.get("image_urls"))
            except Exception:
                row["images"] = []
            triggered_rows.append(row)
    with _TRIGGER_CFG_LOCK:
        if len(_TRIGGER_RESULT_CACHE) > 4:
            _TRIGGER_RESULT_CACHE.clear()
        _TRIGGER_RESULT_CACHE[cache_key] = (now, triggered_rows)
    page = [dict(r) for r in triggered_rows[offset:offset + limit]]
    return {"rows": page, "count": len(page), "total": len(triggered_rows),
            "limit": limit, "offset": offset, "triggered": True}


def _messages_filtered(query, chat, sender, date_from, date_to, kind, has_images, limit, offset, at_fm=False):
    """组合筛选直查 fmbot 实时归档 room_logs（旧 chat_log 停在 12-08 且全表扫描慢）。"""
    import sqlite3 as _sq
    limit = max(1, min(200, int(limit or 30))); offset = max(0, int(offset or 0))
    where = ["1=1"]; params: list = []
    if query:
        where.append("(content LIKE ? OR sender_name LIKE ? OR sender_id LIKE ?)")
        params += [f"%{query}%"] * 3
    if chat:
        where.append("conv_key IN (?, ?, ?, ?)")
        params += [f"qq_group_{chat}", f"qq_priv_{chat}", f"mx_room_{chat}", str(chat)]
    if sender:
        where.append("(sender_id = ? OR sender_name LIKE ?)")
        params += [str(sender), f"%{sender}%"]
    if kind == "private":
        where.append("conv_key LIKE 'qq_priv_%'")
    elif kind == "group":
        where.append("conv_key NOT LIKE 'qq_priv_%'")
    for val, op, add_day in ((date_from, ">=", 0), (date_to, "<", 1)):
        if val and re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(val)):
            try:
                dt = datetime.strptime(str(val), "%Y-%m-%d") + timedelta(days=add_day, hours=-8)
                where.append(f"created_at {op} ?")
                params.append(dt.replace(tzinfo=timezone.utc).timestamp())
            except ValueError:
                pass
    if has_images:
        where.append("image_urls IS NOT NULL AND image_urls != '' AND image_urls != '[]'")
    if at_fm:
        where.append("(content LIKE ? OR content LIKE ?)")
        params += [f"%[CQ:at,qq={FM_SELF_ID}%", "%@FM%"]
    w = " WHERE " + " AND ".join(where)
    conn = _sq.connect("file:/fmbot-data/fmbot.db?mode=ro&immutable=1", uri=True, timeout=5)
    conn.row_factory = _sq.Row
    try:
        total = int(conn.execute("SELECT COUNT(*) FROM room_logs" + w, tuple(params)).fetchone()[0])
        raw = conn.execute(
            "SELECT id, conv_key, sender_id, sender_name, content, created_at, image_urls, message_id "
            "FROM room_logs" + w + " ORDER BY id DESC LIMIT ? OFFSET ?",
            tuple(params) + (limit, offset)).fetchall()
    finally:
        conn.close()
    import api_v2 as v2
    rows = []
    for r in raw:
        ck = str(r["conv_key"] or "")
        is_priv = ck.startswith("qq_priv_")
        chat_id = ck.rsplit("_", 1)[-1] if ck.startswith(("qq_group_", "qq_priv_")) else ck.removeprefix("mx_room_")
        row = {"id": r["id"], "platform_key": "PlatformQQ",
               "kind_key": "ChatPrivate" if is_priv else "ChatGroup",
               "chat_id": chat_id, "sender_id": str(r["sender_id"] or ""),
               "sender_username": r["sender_name"] or "",
               "message_id": str(r["message_id"] or ""), "reply_to_message_id": "", "mentions": "",
               "is_bot": 1 if str(r["sender_id"] or "") == FM_SELF_ID else 0,
               "body_text": r["content"] or "",
               "recorded_at": datetime.fromtimestamp(float(r["created_at"] or 0), tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S+0000"),
               "image_urls": r["image_urls"] or "[]"}
        try:
            row["images"] = v2._parse_image_urls(row.get("image_urls"))
        except Exception:
            row["images"] = []
        rows.append(row)
    return {"rows": rows, "count": len(rows), "total": total, "limit": limit, "offset": offset}


def _messages_context(around_id: str, span: int = 25) -> dict:
    import api_v2 as v2
    span = max(5, min(60, int(span or 25)))
    cols = "id, platform_key, kind_key, chat_id, sender_id, sender_username, message_id, reply_to_message_id, mentions, is_bot, body_text, recorded_at, image_urls"
    target = v2._query(f"SELECT {cols} FROM chat_log WHERE id = ?", (around_id,))
    if not target:
        return {"rows": [], "total": 0, "context": True, "error": "未找到该消息（可能为后台自发记录，无归档上下文）"}
    t = target[0]
    before = v2._query(f"SELECT {cols} FROM chat_log WHERE chat_id = ? AND id < ? ORDER BY id DESC LIMIT ?",
                        (t.get("chat_id"), t.get("id"), span))
    after = v2._query(f"SELECT {cols} FROM chat_log WHERE chat_id = ? AND id > ? ORDER BY id ASC LIMIT ?",
                       (t.get("chat_id"), t.get("id"), span))
    rows = list(reversed(before)) + [t] + after
    for row in rows:
        try:
            row["images"] = v2._parse_image_urls(row.get("image_urls"))
        except Exception:
            row["images"] = []
    return {"rows": rows, "count": len(rows), "total": len(rows), "context": True, "target_id": t.get("id")}


def _resolve_owner_id() -> tuple[str, str]:
    """从 fmbot 配置/注册表里找主人 QQ；找不到返回空，绝不猜。"""
    def scan(obj, path=""):
        if isinstance(obj, dict):
            for k, v in obj.items():
                lk = str(k).lower()
                if any(t in lk for t in ("owner", "master", "admin_qq", "superuser")):
                    vals = v if isinstance(v, list) else [v]
                    for x in vals:
                        sx = str(x or "").strip().split(":")[-1]
                        if sx.isdigit() and 5 <= len(sx) <= 13:
                            return sx, f"{path}.{k}"
                r = scan(v, f"{path}.{k}")
                if r[0]:
                    return r
        elif isinstance(obj, list):
            for i, v in enumerate(obj[:50]):
                r = scan(v, f"{path}[{i}]")
                if r[0]:
                    return r
        return "", ""
    for path in ("/v1/config", "/v1/registry"):
        try:
            data = _fmbot_req("GET", path, None, 4.0)
        except Exception:
            continue
        oid, src = scan(data, path)
        if oid:
            return oid, src
    return "", ""


def _compose_send_message(payload: dict) -> tuple[str, str]:
    """把 text/reply_to/at/image 组装成 OneBot CQ 串。返回 (message, error)。"""
    text = str(payload.get("text") or "").strip()
    parts: list[str] = []
    reply_to = str(payload.get("reply_to") or "").strip()
    if reply_to:
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", reply_to):
            return "", "reply_to 格式不正确"
        parts.append(f"[CQ:reply,id={reply_to}]")
    at = payload.get("at") or []
    if isinstance(at, (str, int)):
        at = [at]
    for qq in at[:20]:
        sq = str(qq).strip()
        if sq == "all" or sq.isdigit():
            parts.append(f"[CQ:at,qq={sq}]")
    if text:
        parts.append(text)
    img_b64 = str(payload.get("image_base64") or "").strip()
    if img_b64:
        if "," in img_b64 and img_b64.startswith("data:"):
            img_b64 = img_b64.split(",", 1)[1]
        img_b64 = re.sub(r"\s+", "", img_b64)
        if len(img_b64) > 12_000_000:
            return "", "图片过大（上限约 9MB）"
        if not re.fullmatch(r"[A-Za-z0-9+/=]+", img_b64):
            return "", "图片数据格式不正确"
        parts.append(f"[CQ:image,file=base64://{img_b64}]")
    img_url = str(payload.get("image_url") or "").strip()
    if img_url:
        if not img_url.startswith(("http://", "https://")):
            return "", "image_url 必须是 http(s) 地址"
        parts.append(f"[CQ:image,file={img_url}]")
    if not parts:
        return "", "缺少 text 或图片"
    return "".join(parts), ""


# ── 撤回归档：domain /recalls 只保留最近 30 条，后台每次拉取时落盘累积 ──
RECALL_ARCHIVE_PATH = STATE_PATH.parent / "recall-archive.json"
_RECALL_CACHE: dict = {"ts": 0.0, "data": []}


def _recall_archive_load() -> list[dict]:
    try:
        v = json.loads(RECALL_ARCHIVE_PATH.read_text(encoding="utf-8"))
        return v if isinstance(v, list) else []
    except Exception:
        return []


def _live_recalls() -> list[dict]:
    """fmbot 实时归档里被标记撤回的行（room_logs.recalled_at>0），原文+归档图片都在。"""
    import sqlite3
    try:
        conn = sqlite3.connect("file:/fmbot-data/fmbot.db?mode=ro&immutable=1", uri=True, timeout=3)
        try:
            rows = conn.execute(
                "SELECT conv_key, sender_id, sender_name, content, created_at, image_urls, message_id, recalled_at "
                "FROM room_logs WHERE recalled_at>0 ORDER BY recalled_at DESC LIMIT 2000").fetchall()
        finally:
            conn.close()
    except Exception:
        return []
    out = []
    for conv, sid, sname, content, _ts, imgs, mid, rts in rows:
        try:
            images = json.loads(imgs or "[]")
        except Exception:
            images = []
        gid = str(conv or "").rsplit("_", 1)[-1]
        out.append({"message_id": str(mid or ""), "group_id": gid,
                    "sender_id": str(sid or ""), "sender_name": str(sname or ""),
                    "text": str(content or ""), "image_urls": images if isinstance(images, list) else [],
                    "recalled_ts": float(rts or 0), "live": True})
    return out


def _recalls_all() -> list[dict]:
    now = time.time()
    if now - _RECALL_CACHE["ts"] < 15 and _RECALL_CACHE["data"]:
        return _RECALL_CACHE["data"]
    archived = {str(r.get("message_id")): r for r in _recall_archive_load() if r.get("message_id")}
    for r in _live_recalls():
        if r.get("message_id"):
            archived[str(r["message_id"])] = r
    try:
        raw = fetch_domain("/recalls")
        items = raw.get("data") if isinstance(raw, dict) else None
        if isinstance(items, dict):
            items = items.get("items") or items.get("recalls") or items.get("rows") or []
        for it in items or []:
            if isinstance(it, dict) and it.get("message_id"):
                archived[str(it["message_id"])] = it
        rows = sorted(archived.values(), key=lambda r: float(r.get("recalled_ts") or 0), reverse=True)[:2000]
        with LOCK:
            RECALL_ARCHIVE_PATH.parent.mkdir(parents=True, exist_ok=True)
            tmp = RECALL_ARCHIVE_PATH.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
            tmp.replace(RECALL_ARCHIVE_PATH)
            try:
                RECALL_ARCHIVE_PATH.chmod(0o600)
            except OSError:
                pass
    except Exception:
        rows = sorted(archived.values(), key=lambda r: float(r.get("recalled_ts") or 0), reverse=True)
    _RECALL_CACHE.update(ts=now, data=rows)
    return rows


def _recall_row(rec: dict) -> dict:
    ts = float(rec.get("recalled_ts") or 0)
    imgs = rec.get("image_urls") or []
    return {
        "id": f"recall-{rec.get('message_id')}",
        "message_id": str(rec.get("message_id") or ""),
        "platform_key": "PlatformQQ", "kind_key": "ChatGroup",
        "chat_id": str(rec.get("group_id") or ""),
        "sender_id": str(rec.get("sender_id") or ""),
        "sender_username": str(rec.get("sender_name") or ""),
        "is_bot": 0, "body_text": str(rec.get("text") or ""),
        "recorded_at": datetime.utcfromtimestamp(ts).strftime("%Y-%m-%dT%H:%M:%SZ") if ts else "",
        "images": imgs if isinstance(imgs, list) else [],
        "recalled": True, "recall_text": str(rec.get("text") or ""),
        "recalled_at": ts, "recall_only": True,
    }


def _merge_recalls(data: dict, chat: str, inject: bool = False) -> dict:
    if not isinstance(data, dict) or not isinstance(data.get("rows"), list):
        return data
    recalls = _recalls_all()
    by_mid = {str(r.get("message_id")): r for r in recalls if r.get("message_id")}
    seen = set()
    for row in data["rows"]:
        if not isinstance(row, dict):
            continue
        mid = str(row.get("message_id") or "")
        if mid:
            seen.add(mid)
        rec = by_mid.get(mid)
        if rec:
            row["recalled"] = True
            row["recall_text"] = str(rec.get("text") or row.get("body_text") or "")
            row["recalled_at"] = rec.get("recalled_ts")
            if not row.get("images") and rec.get("image_urls"):
                row["images"] = rec["image_urls"]
    if inject and chat:
        extra = [_recall_row(r) for r in recalls
                 if str(r.get("group_id") or "") == str(chat).split(":")[-1]
                 and str(r.get("message_id")) not in seen]
        if extra:
            data = dict(data)
            data["rows"] = sorted(list(data["rows"]) + extra,
                                   key=lambda r: _parse_ts(r.get("recorded_at")), reverse=True)
    return data


def _recalls_filtered(chat, sender, query, date_from, date_to, limit, offset):
    limit = max(1, min(200, int(limit or 30)))
    offset = max(0, int(offset or 0))
    rows = []
    for rec in _recalls_all():
        row = _recall_row(rec)
        if chat and row["chat_id"] != str(chat).split(":")[-1]:
            continue
        if sender and sender not in (row["sender_id"], row["sender_username"]) and sender not in row["sender_username"]:
            continue
        if query and query.lower() not in (row["body_text"] + row["sender_username"]).lower():
            continue
        day = ""
        if row["recalled_at"]:
            day = datetime.utcfromtimestamp(float(row["recalled_at"]) + 8 * 3600).strftime("%Y-%m-%d")
        if date_from and day < date_from:
            continue
        if date_to and day > date_to:
            continue
        rows.append(row)
    total = len(rows)
    return {"rows": rows[offset:offset + limit], "count": len(rows[offset:offset + limit]),
            "total": total, "limit": limit, "offset": offset, "recalls_only": True,
            "note": "撤回原文来自实时归档标记（新撤回自动落盘，图片已归档可看）；旧记录为历史累积"}


# ── 链接标题预览（SSRF 防护 + 缓存）──
_LINK_CACHE: dict = {}


def _link_preview(url: str) -> dict:
    import html as _html
    import ipaddress
    import socket
    url = str(url or "").strip()
    if not url.startswith(("http://", "https://")) or len(url) > 2000:
        return {"ok": False, "error": "仅支持 http(s) 链接"}
    if url in _LINK_CACHE and time.time() - _LINK_CACHE[url][0] < 3600:
        return _LINK_CACHE[url][1]
    host = urlparse(url).hostname or ""
    try:
        for info in socket.getaddrinfo(host, None):
            ip = ipaddress.ip_address(info[4][0])
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
                return {"ok": False, "error": "内网地址不预览"}
    except Exception:
        return {"ok": False, "error": "域名解析失败"}
    try:
        req = Request(url, headers={"User-Agent": "Mozilla/5.0 FMAdminPreview", "Accept": "text/html"})
        with urlopen(req, timeout=6) as resp:
            ctype = resp.headers.get_content_type()
            if "html" not in ctype:
                return {"ok": False, "error": f"非网页内容（{ctype}）", "url": url}
            raw = resp.read(512 * 1024)
        text = raw.decode("utf-8", errors="ignore")
        def meta(prop):
            for tag in re.findall(r"<meta[^>]+>", text, re.I):
                if prop.lower() in tag.lower():
                    mm = re.search(r'content\s*=\s*"([^"]*)"', tag, re.I) or re.search(r"content\s*=\s*'([^']*)'", tag, re.I)
                    if mm:
                        return _html.unescape(mm.group(1)).strip()
            return ""
        m = re.search(r"<title[^>]*>(.*?)</title>", text, re.I | re.S)
        title = meta("og:title") or (_html.unescape(re.sub(r"\s+", " ", m.group(1))).strip() if m else "")
        result = {"ok": bool(title), "url": url, "title": title[:200],
                  "description": (meta("og:description") or meta("description"))[:300],
                  "image": meta("og:image")[:500], "site": meta("og:site_name")[:80] or host}
        if not title:
            result["error"] = "未解析到标题"
    except Exception as e:
        result = {"ok": False, "url": url, "error": sanitize_error(e)}
    _LINK_CACHE[url] = (time.time(), result)
    if len(_LINK_CACHE) > 200:
        _LINK_CACHE.clear(); _LINK_CACHE[url] = (time.time(), result)
    return result


def record_audit(action: str, collection: str, item_id: str, actor: str = "admin") -> None:
    try:
        import api_v5 as _v5
        item_id = _v5.sanitize_audit_item(item_id)
    except Exception:
        item_id = sanitize_error(item_id)
    with LOCK:
        _state_mem_ensure()
        audit = _STATE_MEM["audit"] or []
        audit.append({
            "action": action,
            "collection": collection,
            "item_id": item_id,
            "actor": actor[:80] or "admin",
            "at": time.time(),
        })
        _STATE_MEM["audit"] = audit[-AUDIT_LIMIT:]
        _schedule_state_flush()


def fetch_domain(path: str, query: str = "") -> dict:
    # 既有 bug：DOMAIN_READS 里有些 path 自带 query（如 /library/search?limit=50），
    # 再拼 "?" + query 会变成 "...?limit=50?limit=2"，domain 侧 int("50?limit=2") 直接抛异常 → 503。
    # 所以 path 已带 ? 时用 & 续接。
    target = DOMAIN_URL + path
    if query:
        target += ("&" if "?" in path else "?") + query
    request = Request(target, headers={"Accept": "application/json"})
    try:
        with urlopen(request, timeout=12) as response:
            return {"ok": True, "data": json.loads(response.read().decode("utf-8"))}
    except Exception as error:  # The dashboard must show partial outages instead of failing entirely.
        result = {"ok": False, "error": sanitize_error(error), "path": path}
        record_error("domain", result["error"], path=path)
        return result


def global_search(keyword: str) -> dict:
    """Search read-only domain indexes concurrently and return small result sets."""
    q = keyword.strip()[:120]
    if not q:
        return {"groups": [], "users": [], "messages": [], "library": [], "contests": [], "scores": []}
    jobs = {
        "groups": lambda: fetch_domain("/groups"),
        "messages": lambda: fetch_domain("/recent_messages", urlencode({"q": q, "limit": 20})),
        "library": lambda: fetch_domain("/library/search", urlencode({"q": q, "limit": 20})),
        "contests": lambda: fetch_domain("/contest/search", urlencode({"q": q, "limit": 20})),
        "scores": lambda: fetch_domain("/scores", urlencode({"q": q, "limit": 20})),
    }
    def items(value):
        if isinstance(value, list):
            return value
        if isinstance(value, dict):
            for key in ("items", "rows", "results", "data"):
                if isinstance(value.get(key), list):
                    return value[key]
        return []
    results = {}
    with ThreadPoolExecutor(max_workers=len(jobs)) as executor:
        futures = {name: executor.submit(job) for name, job in jobs.items()}
        for name, future in futures.items():
            try:
                result = future.result()
                results[name] = items(result.get("data")) if result.get("ok") else []
            except Exception:
                results[name] = []
    groups = [x for x in results.get("groups", []) if q.lower() in str(x.get("display_name", x.get("group_name", ""))).lower()]
    messages = results.get("messages", [])
    users = []
    seen_users = set()
    for item in messages:
        user = str(item.get("sender_name") or item.get("sender_id") or "").strip()
        if user and q.lower() in user.lower() and user not in seen_users:
            seen_users.add(user)
            users.append({"sender_name": user, "sender_id": item.get("sender_id")})
    return {
        "groups": groups[:5],
        "users": users[:5],
        "messages": [x for x in messages if q.lower() in str(x.get("text", "")).lower()][:5],
        "library": results.get("library", [])[:5],
        "contests": results.get("contests", [])[:5],
        "scores": results.get("scores", [])[:5],
    }


def fetch_domain_binary(path: str, query: str = "") -> tuple[bytes, str] | None:
    # 同 fetch_domain：path 自带 query 时必须用 & 续接，否则 domain 收到两个 "?"。
    target = DOMAIN_URL + path
    if query:
        target += ("&" if "?" in path else "?") + query
    request = Request(target, headers={"Accept": "image/png"})
    try:
        with urlopen(request, timeout=8) as response:
            return response.read(), response.headers.get_content_type()
    except Exception as error:
        record_error("domain", error)
        return None


def proxy_domain_post(path: str, payload: dict, timeout: float = 4) -> dict:
    request = Request(DOMAIN_URL + path, data=json.dumps(payload).encode("utf-8"),
                      headers={"Accept": "application/json", "Content-Type": "application/json"}, method="POST")
    try:
        with urlopen(request, timeout=timeout) as response:
            return {"ok": True, "data": json.loads(response.read().decode("utf-8"))}
    except HTTPError as error:
        return {"ok": False, "error": f"FM Domain 返回 HTTP {error.code}。"}
    except Exception as error:
        return {"ok": False, "error": sanitize_error(error)}


def test_model_connection(payload: dict) -> dict:
    base_url = str(payload.get("base_url") or "").rstrip("/")
    model = str(payload.get("model") or "").strip()
    api_key = str(payload.get("api_key") or "").strip()
    if not base_url or not model or not api_key:
        return {"ok": False, "error": "测试连接需要 base_url、model 和 api_key。"}
    started = time.monotonic()
    request = Request(base_url + "/chat/completions", data=json.dumps({"model": model, "messages": [{"role": "user", "content": "ping"}], "max_tokens": 8}).encode(), headers={"Authorization": "Bearer " + api_key, "Content-Type": "application/json"}, method="POST")
    try:
        with urlopen(request, timeout=15) as response:
            json.loads(response.read().decode("utf-8"))
        return {"ok": True, "elapsed_ms": round((time.monotonic() - started) * 1000)}
    except HTTPError as error:
        return {"ok": False, "error": f"模型接口返回 HTTP {error.code}。"}
    except Exception as error:
        return {"ok": False, "error": sanitize_error(error)}


def compare_models(payload: dict) -> dict:
    prompt = str(payload.get("prompt") or "").strip()
    requested = payload.get("models")
    if not prompt:
        return {"ok": False, "error": "测试 prompt 不能为空。"}
    snapshot = fetch_rpc("config.snapshot")
    snapshot_data = snapshot.get("data") if snapshot.get("ok") else {}
    configured = snapshot_data.get("models", []) if isinstance(snapshot_data, dict) else []
    if isinstance(requested, list) and requested:
        names = {str(x.get("model") if isinstance(x, dict) else x) for x in requested}
        configured = [x for x in configured if str(x.get("model") or x.get("name")) in names]
    if not configured:
        return {"ok": False, "error": "当前运行时没有可用于对比的模型。"}

    def run(item):
        name = str(item.get("model") or item.get("name") or item.get("provider") or "-")
        base_url = str(item.get("base_url") or item.get("baseUrl") or "").rstrip("/")
        api_key = str(item.get("api_key") or item.get("apiKey") or "").strip()
        if not base_url or not api_key:
            return {"model": name, "ok": False, "error": "运行时配置缺少接口地址或 API Key。"}
        started = time.monotonic()
        request = Request(base_url + "/chat/completions", data=json.dumps({"model": name, "messages": [{"role": "user", "content": prompt}], "max_tokens": 512}).encode(), headers={"Authorization": "Bearer " + api_key, "Content-Type": "application/json"}, method="POST")
        try:
            with urlopen(request, timeout=30) as response:
                result = json.loads(response.read().decode("utf-8"))
            choices = result.get("choices") or []
            message = choices[0].get("message", {}) if choices else {}
            return {"model": name, "ok": True, "content": message.get("content", ""), "elapsed_ms": round((time.monotonic() - started) * 1000), "usage": result.get("usage")}
        except HTTPError as error:
            return {"model": name, "ok": False, "error": f"模型接口返回 HTTP {error.code}。", "elapsed_ms": round((time.monotonic() - started) * 1000)}
        except Exception as error:
            return {"model": name, "ok": False, "error": sanitize_error(error), "elapsed_ms": round((time.monotonic() - started) * 1000)}

    with ThreadPoolExecutor(max_workers=min(3, len(configured))) as executor:
        results = list(executor.map(run, configured[:3]))
    return {"ok": True, "results": results}


def test_persona(payload: dict) -> dict:
    persona = str(payload.get("persona") or payload.get("content") or "").strip()
    message = str(payload.get("message") or "").strip()
    if not persona or not message:
        return {"ok": False, "error": "人设内容和测试消息不能为空。"}
    snapshot = fetch_rpc("config.snapshot")
    config = snapshot.get("data") if snapshot.get("ok") else {}
    models = config.get("models", []) if isinstance(config, dict) else []
    model = next((x for x in models if isinstance(x, dict) and x.get("current")), None)
    if not isinstance(model, dict):
        model = models[0] if models and isinstance(models[0], dict) else {}
    name = str(model.get("model") or model.get("name") or model.get("provider") or "").strip()
    base_url = str(model.get("base_url") or model.get("baseUrl") or "").rstrip("/")
    api_key = str(model.get("api_key") or model.get("apiKey") or "").strip()
    if RUNTIME_CONFIG:
        try:
            with open(RUNTIME_CONFIG, "rb") as config_file:
                providers = tomllib.load(config_file).get("llm", {}).get("chat_provider", {})
            private_model = providers.get(str(model.get("provider") or ""), {})
            if isinstance(private_model, dict):
                base_url = str(private_model.get("base_url") or base_url).rstrip("/")
                api_key = str(private_model.get("api_key") or api_key).strip()
                name = str(private_model.get("model") or name).strip()
        except (OSError, tomllib.TOMLDecodeError):
            pass
    if not name or not base_url or not api_key:
        return {"ok": False, "error": "当前运行时模型缺少接口地址、模型 ID 或 API Key。"}
    started = time.monotonic()
    request = Request(base_url + "/chat/completions", data=json.dumps({
        "model": name,
        "messages": [{"role": "system", "content": persona}, {"role": "user", "content": message}],
        "max_tokens": 512,
    }).encode(), headers={"Authorization": "Bearer " + api_key, "Content-Type": "application/json"}, method="POST")
    try:
        with urlopen(request, timeout=30) as response:
            result = json.loads(response.read().decode("utf-8"))
        choices = result.get("choices") or []
        content = (choices[0].get("message") or {}).get("content", "") if choices else ""
        return {"ok": True, "model": name, "content": content, "elapsed_ms": round((time.monotonic() - started) * 1000), "usage": result.get("usage")}
    except HTTPError as error:
        return {"ok": False, "error": f"模型接口返回 HTTP {error.code}。", "elapsed_ms": round((time.monotonic() - started) * 1000)}
    except Exception as error:
        return {"ok": False, "error": sanitize_error(error), "elapsed_ms": round((time.monotonic() - started) * 1000)}


def score_user_detail(username: str) -> dict:
    """Aggregate all competition scores for one user, including legacy raw shapes."""
    result = fetch_domain("/competition/scores", urlencode({"name": username, "limit": 5000, "include_total": 1}))
    payload = result.get("data") if result.get("ok") else {}
    source_items = payload if isinstance(payload, list) else (payload.get("items", []) if isinstance(payload, dict) else [])
    ai_result = fetch_domain("/ai-contest/scores", urlencode({"name": username, "limit": 5000, "include_total": 1}))
    ai_payload = ai_result.get("data") if ai_result.get("ok") else {}
    ai_items = ai_payload if isinstance(ai_payload, list) else (ai_payload.get("items", []) if isinstance(ai_payload, dict) else [])
    for item in ai_items:
        if isinstance(item, dict):
            item = dict(item)
            item["source_group"] = "AI赛文榜"
            item["event_type"] = "AI赛文榜"
            source_items.append(item)
    def unwrap(item):
        value = item
        for key in ("raw", "source", "data", "record"):
            if isinstance(value, dict) and isinstance(value.get(key), dict):
                value = {**value, **value[key]}
        return value if isinstance(value, dict) else {}
    def text(item, *keys):
        item = unwrap(item)
        for key in keys:
            value = item.get(key)
            if value is not None and str(value).strip():
                return str(value).strip()
        return ""
    def number(item, *keys):
        value = text(item, *keys).replace("%", "").replace(",", "")
        try:
            return float(value)
        except ValueError:
            return None
    def event_name(item):
        explicit = text(item, "event_type", "competition_type")
        source = text(item, "source")
        group = text(item, "source_group", "group_name")
        value = explicit or source or group or text(item, "competition", "contest", "title", "name") or "其他赛事"
        lowered = value.lower()
        if group in {"AI每日赛文", "AI赛文榜"} or explicit == "AI赛文榜": return "AI赛文榜"
        if value in {"tiger", "虎杯"} or "tiger" in lowered: return "虎杯榜"
        if value in {"champ", "锦标赛"} or "champ" in lowered or "锦标赛" in value: return "锦标赛榜"
        if value in {"comp", "speed", "fast", "极速杯"} or "极速杯" in value: return "极速杯榜"
        if source in {"cosmobot_live", "qq_live", "cosmobot_backfill", ""} and group:
            if group == "AI每日赛文" or group == "AI赛文榜": return "AI赛文榜"
            if group in {"虎杯", "锦标赛", "极速杯"}: return group + "榜"
            return group + "群赛文榜"
        return value if value.endswith("榜") else value + "榜"
    rows = []
    needle = username.strip().lower()
    seen_records = set()
    for original in source_items:
        item = unwrap(original)
        identity = text(item, "user_name", "username", "sender_name", "name", "user_id", "sender_id")
        if needle and needle not in identity.lower():
            continue
        record_key = text(item, "record_id", "message_id", "id")
        if not record_key:
            record_key = "|".join((text(item, "ts", "received_at", "occurred_at"), text(item, "speed"), text(item, "group_id", "group_name", "source_group")))
        if record_key in seen_records:
            continue
        seen_records.add(record_key)
        speed = number(item, "speed", "best_speed", "average_speed")
        accuracy = number(item, "accuracy", "acc", "accuracy_rate", "key_rate")
        occurred = text(item, "occurred_at", "ts", "received_at", "timestamp", "time", "created_at", "score_time", "date", "competition_date")
        display_time = occurred
        try:
            stamp = float(occurred)
            if stamp > 100000000:
                display_time = time.strftime("%m-%d %H:%M", time.localtime(stamp))
        except (TypeError, ValueError):
            pass
        rows.append({
            "occurred_at": occurred, "date": display_time, "display_time": display_time,
            "event_type": event_name(item), "title": text(item, "title", "contest", "competition", "source_group") or event_name(item),
            "group_name": text(item, "group_name", "source_group", "group_id") or "-", "group_id": text(item, "group_id"),
            "speed": speed, "keystroke": number(item, "keystroke", "key", "kpm"),
            "code_length": number(item, "code_length", "codelength", "codeLength"),
            "accuracy": accuracy, "acc": accuracy,
        })
    def sort_key(row):
        try: return float(row["occurred_at"])
        except (ValueError, TypeError): return 0
    rows.sort(key=sort_key, reverse=True)
    speeds = [x["speed"] for x in rows if x["speed"] is not None and x["speed"] > 0]
    accuracies = [x["accuracy"] for x in rows if x["accuracy"] is not None and x["accuracy"] > 0]
    categories = {}
    for row in rows:
        bucket = categories.setdefault(row["event_type"], [])
        bucket.append(row)
    category_rows = [{"name": name, "attempts": len(values), "best_speed": max((x["speed"] for x in values if x["speed"] is not None), default=0), "average_speed": round(sum(x["speed"] for x in values if x["speed"] is not None) / max(1, len([x for x in values if x["speed"] is not None])), 2)} for name, values in categories.items()]
    trend = list(reversed(rows[:500]))
    return {"ok": True, "data": {
        "username": username, "attempts": len(rows), "best_speed": max(speeds, default=0),
        "average_speed": round(sum(speeds) / len(speeds), 2) if speeds else 0,
        "best_accuracy": max(accuracies, default=0), "average_accuracy": round(sum(accuracies) / len(accuracies), 2) if accuracies else 0,
        "trend": [{"date": x["date"], "speed": x["speed"] or 0, "accuracy": x["accuracy"] or 0, "event_type": x["event_type"]} for x in trend],
        "categories": category_rows, "history": rows, "total": len(rows), "best": sorted(rows, key=lambda x: x["speed"] or 0, reverse=True)[:5],
    }}


def score_user_sources(username: str) -> dict:
    detail = score_user_detail(username)
    payload = detail.get("data", {}) if isinstance(detail, dict) else {}
    categories = payload.get("categories", []) if isinstance(payload, dict) else []
    return {"ok": True, "data": {
        "username": username,
        "sources": [{"name": str(item.get("name")), "attempts": int(item.get("attempts", 0) or 0)} for item in categories if item.get("name")],
    }}


def score_user_fm_detail(username: str, days: int = 30) -> dict:
    """Read daily leaderboard rows through FM's public APIs, without score tables."""
    days = max(1, min(int(days or 30), 365))
    today = datetime.now().date()
    sources = [("champ", "锦标赛榜"), ("comp", "极速杯榜"), ("tiger", "虎杯榜")]
    sources += [
        ("极速联赛", "极速联赛群赛文榜"), ("五笔修炼基地", "五笔修炼基地群赛文榜"),
        ("帝隆", "帝隆群赛文榜"), ("梦幻打字阁", "梦幻打字阁群赛文榜"),
        ("092五笔正规闲聊群", "092五笔正规闲聊群群赛文榜"), ("倉頡之友", "倉頡之友群赛文榜"),
        ("小鹤进修班", "小鹤进修班群赛文榜"),
    ]
    jobs = []
    for offset in range(days):
        date = (today - timedelta(days=offset)).isoformat()
        for source, label in sources:
            jobs.append((date, source, label))
    def query_one(job):
        date, source, label = job
        try:
            result = fetch_domain("/competition/live", urlencode({"source": source, "date": date, "soft": 1}))
            payload = result.get("data") if result.get("ok") else {}
            rows = payload.get("rows", []) if isinstance(payload, dict) else []
            return date, label, rows
        except Exception:
            return date, label, []
    matches = []
    with ThreadPoolExecutor(max_workers=12) as executor:
        for date, label, rows in executor.map(query_one, jobs):
            for row in rows:
                if not isinstance(row, dict):
                    continue
                name = str(row.get("name") or row.get("user_name") or "").strip()
                if username.strip().lower() not in name.lower():
                    continue
                matches.append({
                    "display_time": date, "date": date, "occurred_at": date,
                    "event_type": label, "title": label, "group_name": label,
                    "speed": row.get("speed"), "keystroke": row.get("key"),
                    "code_length": row.get("code"), "accuracy": row.get("acc"), "acc": row.get("acc"),
                    "user_name": name,
                })
    # AI leaderboard is also consumed as an FM endpoint; it is not read from
    # the admin/domain score tables.
    for offset in range(days):
        date = (today - timedelta(days=offset)).isoformat()
        try:
            result = fetch_domain("/ai-contest/leaderboard", urlencode({"date": date}))
            payload = result.get("data") if result.get("ok") else {}
            rows = payload.get("rows", []) if isinstance(payload, dict) else []
            for row in rows:
                name = str(row.get("name") or row.get("user_name") or "").strip() if isinstance(row, dict) else ""
                if username.strip().lower() in name.lower():
                    matches.append({"display_time": date, "date": date, "occurred_at": date, "event_type": "AI赛文榜", "title": "AI赛文榜", "group_name": "AI赛文榜", "speed": row.get("speed"), "keystroke": row.get("key"), "code_length": row.get("code"), "accuracy": row.get("acc"), "acc": row.get("acc"), "user_name": name})
        except Exception:
            pass
    matches.sort(key=lambda row: (row["date"], row["event_type"]), reverse=True)
    speeds = [float(x["speed"]) for x in matches if str(x.get("speed", "")).replace(".", "", 1).isdigit()]
    accuracy = [float(x["accuracy"]) for x in matches if str(x.get("accuracy", "")).replace(".", "", 1).isdigit()]
    grouped = {}
    for row in matches: grouped.setdefault(row["event_type"], []).append(row)
    categories = [{"name": name, "attempts": len(rows), "best_speed": max((float(x["speed"]) for x in rows if str(x.get("speed", "")).replace(".", "", 1).isdigit()), default=0), "average_speed": round(sum(float(x["speed"]) for x in rows if str(x.get("speed", "")).replace(".", "", 1).isdigit()) / max(1, len([x for x in rows if str(x.get("speed", "")).replace(".", "", 1).isdigit()])), 2)} for name, rows in grouped.items()]
    return {"ok": True, "data": {"username": username, "attempts": len(matches), "best_speed": max(speeds, default=0), "average_speed": round(sum(speeds) / len(speeds), 2) if speeds else 0, "best_accuracy": max(accuracy, default=0), "average_accuracy": round(sum(accuracy) / len(accuracy), 2) if accuracy else 0, "total": len(matches), "trend": matches, "history": matches, "categories": categories}}


def _percentile_nearest(values: list, pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = max(0, min(len(ordered) - 1, int(-(-pct * len(ordered) // 100)) - 1))
    return float(ordered[idx])


def error_stats() -> dict:
    errors = [x for x in read_state().get("recent_errors", []) if not _is_legacy_rpc_disabled(x)]
    by_component = {}
    daily = {}
    slow_daily = {}
    slow_by_path: dict[str, dict] = {}
    today = time.strftime("%Y-%m-%d")
    for item in errors:
        stamp = float(item.get("at", 0) or 0)
        day = time.strftime("%Y-%m-%d", time.localtime(stamp)) if stamp else "未知"
        if str(item.get("component") or "") == "slow":
            slow_daily[day] = slow_daily.get(day, 0) + 1
            text = str(item.get("error") or "")
            m_ms = re.search(r"慢接口\s*([0-9]+(?:\.[0-9]+)?)ms", text)
            path = str(item.get("path") or "").strip()
            if not path and "：" in text:
                path = text.rsplit("：", 1)[-1].strip()
            path = path.split("?")[0][:160] or "未知接口"
            agg = slow_by_path.setdefault(path, {"path": path, "count": 0, "today": 0, "ms": [], "last_at": 0.0})
            agg["count"] += 1
            if day == today:
                agg["today"] += 1
            if m_ms:
                agg["ms"].append(float(m_ms.group(1)))
            agg["last_at"] = max(agg["last_at"], stamp)
            continue
        component = str(item.get("component") or "system")
        by_component[component] = by_component.get(component, 0) + 1
        daily[day] = daily.get(day, 0) + 1
    now = time.time()
    trend = [{"date": time.strftime("%Y-%m-%d", time.localtime(now - 86400 * i)), "count": daily.get(time.strftime("%Y-%m-%d", time.localtime(now - 86400 * i)), 0)} for i in range(6, -1, -1)]
    slow_rank = []
    for agg in slow_by_path.values():
        ms = agg.pop("ms")
        slow_rank.append({**agg,
                          "p50_ms": round(_percentile_nearest(ms, 50)),
                          "p95_ms": round(_percentile_nearest(ms, 95)),
                          "max_ms": round(max(ms)) if ms else 0,
                          "avg_ms": round(sum(ms) / len(ms)) if ms else 0})
    slow_rank.sort(key=lambda x: (-x["count"], -x["p95_ms"], -x["max_ms"]))
    return {"ok": True, "data": {"by_component": [{"name": k, "count": v} for k, v in sorted(by_component.items())], "trend": trend, "slow_today": slow_daily.get(today, 0), "slow_total": sum(slow_daily.values()), "slow_threshold_ms": SLOW_REQUEST_MS, "slow_by_path": slow_rank[:15], "items": list(reversed(errors))[:100]}}


def model_stats() -> dict:
    result = fetch_rpc("audit.recent", {"limit": 500})
    raw = result.get("data") if result.get("ok") else []
    events = raw if isinstance(raw, list) else (raw.get("entries", raw.get("items", [])) if isinstance(raw, dict) else [])
    totals = {}
    for event in events:
        value = event.get("event", event) if isinstance(event, dict) else {}
        if not isinstance(value, dict):
            continue
        model = str(value.get("model") or value.get("model_name") or value.get("provider") or "未标注")
        usage = value.get("usage") if isinstance(value.get("usage"), dict) else {}
        tokens = int(usage.get("total_tokens") or value.get("total_tokens") or 0)
        elapsed = float(value.get("elapsed_ms") or value.get("duration_ms") or value.get("latency_ms") or 0)
        item = totals.setdefault(model, {"name": model, "calls": 0, "tokens": 0, "elapsed": 0})
        item["calls"] += 1
        item["tokens"] += tokens
        item["elapsed"] += elapsed
    models = [{**x, "average_ms": round(x["elapsed"] / x["calls"]) if x["calls"] else 0} for x in totals.values()]
    return {"ok": True, "data": {"models": models, "distribution": [{"name": x["name"], "value": x["tokens"]} for x in models], "trend": []}}


def log_stream() -> dict:
    overview = observability_overview({})
    errors = overview.get("recent_errors", [])
    return {"ok": True, "data": {"items": [{**x, "level": "ERROR", "service": x.get("component", "admin")} for x in errors], "services": overview.get("domain", {})}}


def fetch_rpc(method: str, params: dict | None = None, timeout: float | None = None) -> dict:
    """Call one read-only RPC method without exposing the bearer token."""
    if not RPC_ENABLED:
        # 旧 Cosmobot 已下线、现行 fmbot 不依赖此 RPC；未启用是预期状态，
        # 不记异常、不刷日志（此前每次概览/健康检查调用都刷一条今日异常）。
        return {"ok": False, "disabled": True, "error": "Cosmobot RPC 未启用。"}
    if not RPC_TOKEN:
        result = {"ok": False, "error": "Cosmobot RPC 已启用，但未配置 FM_RPC_TOKEN。"}
        record_error("rpc", result["error"])
        return result
    try:
        import websocket

        request = {"jsonrpc": "2.0", "id": "fm-admin-1", "method": method, "params": params or {}}
        connection = websocket.create_connection(
            f"ws://{RPC_HOST}:{RPC_PORT}/rpc",
            timeout=(float(timeout) if timeout is not None else RPC_TIMEOUT),
            header=[f"Authorization: Bearer {RPC_TOKEN}"],
        )
        try:
            connection.send(json.dumps(request, ensure_ascii=False))
            response = json.loads(connection.recv())
        finally:
            connection.close()
        if "error" in response:
            error = response["error"]
            message = error.get("message", "RPC 请求失败") if isinstance(error, dict) else str(error)
            result = {"ok": False, "error": sanitize_error(message)}
            record_error("rpc", result["error"])
            return result
        return {"ok": True, "data": response.get("result")}
    except Exception as error:  # Runtime telemetry must degrade independently.
        result = {"ok": False, "error": sanitize_error(error)}
        record_error("rpc", result["error"])
        return result


# ── RPC 转发白名单 ────────────────────────────────────────────────────────
# 管理面板可用的机器人 RPC 方法。面板本身已鉴权，这里是纵深防御：
# 一个被窃取的会话 cookie 不应该等于机器人的完全控制权。
RPC_ALLOW = {
    # 会话（读）
    "chat.list_sessions", "chat.get_session", "chat.history",
    # 会话（写）
    "chat.open_session", "chat.send", "chat.rename_session", "chat.delete_session",
    "chat.fork", "chat.upload_attachment",
    # 媒体
    "media.stats", "media.get", "media.delete", "media.gc", "media.resolve_source",
    # 资源
    "resource.list", "resource.detail", "resource.rename", "resource.keep_alive",
    "resource.make_permanent", "resource.destroy", "resource.destroy_associated",
    # 并发与任务
    "concurrency.list", "concurrency.lookup", "concurrency.await", "concurrency.cancel",
    # 直发消息（机器人自有扩展方法）
    "send_direct_message",
}

# 只读的遥测类方法按前缀放行
# P3-a: 前缀白名单负责「这个方法能不能转发」，动作级策略负责「这个动作能不能做」。
#
# 踩过的坑：第一版把 config.model / config.image_model 从 RPC_ALLOW_PREFIX 里删掉，
# 想靠「不放行整个方法」来挡住危险的 add/edit。结果连内部读路径一起挡了——
# 设置页的「模型」表走的是 runtime_config_result("model") -> config.model，
# 于是页面上的模型列表变成 403。前缀该留着，拦截交给下面的动作策略。
RPC_ALLOW_PREFIX = ("audit.", "config.snapshot", "config.model", "config.image_model",
                    "config.persona", "config.trigger")


# P3-a: 配置类方法的动作级白名单。
# None = 该方法名下所有动作都不允许（表里没写的按允许处理）。
# 集合 = 只有列出的动作放行。
#
# 为什么需要这个：config.model / config.image_model 的 add / edit 要传
# base_url + api_key（机器人侧 RuntimeConfig.hs:120-131、142-149），
# 属于「能改基础设施」的操作，不该由面板的通用转发口暴露。
# 读状态（status）要留着，因为「设置」页要显示当前模型与密钥是否已配置。
RPC_ACTION_POLICY = {
    # v3: 允许 switch —— 「模型切换」页用它在线切 provider。bot 侧会先
    # probeChatModel（真实发一条 "Reply with exactly: OK"）再落盘，且只接受
    # 配置文件里已存在的 provider 名，不会引入新的 base_url / api_key。
    "config.model": {"status", "get", "list", "switch"},
    "config.image_model": {"status", "get", "list"},
    "config.persona": {"status", "get", "list", "set", "clear"},
    "config.trigger": {"status", "get", "list", "set", "clear"},
}


def rpc_action_allowed(method: str, params: object) -> bool:
    """配置类方法还要看动作。不在策略表里的方法不受此限。"""
    allowed = RPC_ACTION_POLICY.get(method)
    if allowed is None:
        return True
    action = ""
    if isinstance(params, dict):
        action = str(params.get("action") or "").strip().lower()
    if not action:
        # 不带 action 的调用按读处理（机器人侧默认也是 status 语义）
        return True
    return action in allowed


def rpc_method_allowed(method: str) -> bool:
    """管理面板允许转发的 RPC 方法。"""
    if method in RPC_ALLOW:
        return True
    return any(method.startswith(prefix) for prefix in RPC_ALLOW_PREFIX)


def query_value(query: dict, name: str, default: str = "") -> str:
    values = query.get(name, [])
    return str(values[-1]).strip() if values else default


def _int_arg(value: object, default: int = 0) -> int:
    """查询参数转整数；非法值回退默认值，避免 v2 接口因为 ?days=abc 直接 500。"""
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


_CRON_NAME_HINTS = (
    ("fm-555-pregen", "555 赛文预生成"),
    ("fm-nightly", "免费算力夜间任务"),
    ("fm-alert", "服务看门狗告警"),
    ("fm-mc-backup", "Minecraft 世界备份"),
    ("contest_daily_sync", "赛文同步"),
    ("digest", "群日报汇总"),
    ("memory_distill", "记忆蒸馏"),
    ("self_reflect", "夜间自省"),
    ("self_mirror", "自省笔记镜像"),
    ("ops_agent", "后台宿主机代理"),
    ("acme.sh", "证书续期"),
    ("tiger_daily", "虎杯日报"),
    ("rank-library", "文库难度重算"),
    ("typing_scores", "打字成绩同步"),
    ("sync_contest_scores", "赛文成绩同步"),
    ("memory_sleep", "记忆睡眠整理"),
    ("fm-sentinel", "哨兵巡检"),
    ("daily_self_audit", "每日自审"),
    ("ai-contest", "AI 赛文"),
    ("certbot", "证书续期"),
)


def _cron_timer_name(command: str) -> str:
    for hint, label in _CRON_NAME_HINTS:
        if hint in command:
            return label
    # 兜底：取命令里第一个像脚本/程序的词的 basename
    for token in command.replace('"', " ").replace("'", " ").split():
        if "=" in token and not token.startswith(("/", ".")):
            continue
        base = token.rstrip(";").rsplit("/", 1)[-1]
        if base and base not in {"flock", "-n", "docker", "exec", "python3", "python", "bash", "sh", "root", "fm"}:
            return base[:60]
    return (command[:60] or "cron 任务")


def filtered_audit(query: dict) -> list[dict]:
    state = read_state()
    actor = query_value(query, "actor").lower()
    action = query_value(query, "action").lower()
    collection = query_value(query, "collection").lower()
    try:
        start = float(query_value(query, "from", query_value(query, "start", "0")) or 0)
    except ValueError:
        start = 0
    try:
        end = float(query_value(query, "to", query_value(query, "end", str(time.time()))) or time.time())
    except ValueError:
        end = time.time()
    try:
        limit = max(1, min(int(query_value(query, "limit", "200")), 200))
    except ValueError:
        limit = 200
    items = []
    for item in reversed(state["audit"]):
        try:
            item_at = float(item.get("at", 0))
        except (TypeError, ValueError):
            continue
        if not start <= item_at <= end:
            continue
        if actor and actor not in str(item.get("actor", "admin")).lower():
            continue
        if action and action not in str(item.get("action", "")).lower():
            continue
        if collection and collection not in str(item.get("collection", "")).lower():
            continue
        items.append(item)
        if len(items) >= limit:
            break
    return items


def config_sync_status(snapshot_result: dict) -> dict:
    versions = read_state()["config_versions"]
    latest = versions[-1] if versions else None
    status = {
        "ok": True,
        "last_version_id": latest.get("id") if latest else None,
        "saved": latest is not None,
        "applied": False,
        "reason": None,
    }
    if snapshot_result.get("disabled"):
        status.update(ok=True, applied=True, reason="旧 Cosmobot RPC 未启用，配置同步不适用。")
        return status
    if not snapshot_result.get("ok"):
        status.update(ok=False, applied=False, reason=snapshot_result.get("error", "无法读取 Cosmobot 当前配置。"))
        return status
    if latest is None:
        status["applied"] = True
        status["reason"] = "暂无后台配置变更版本。"
        return status
    current = snapshot_result.get("data")
    status["applied"] = current == latest.get("after")
    if not status["applied"]:
        status["reason"] = "已保存配置与 Cosmobot 当前快照不一致，可能尚未应用或已被其他来源修改。"
    return status


# ── P2: 把并发条目分成「常驻服务 / 底层噪声 / 真正的活」 ──────────────────
# 机器人把 scheduler.worker、qq.connection 这类常驻服务也注册进并发表，
# 它们永远不写 finishedAt，所以「未结束」不等于「在运行」。
# ⚠️ 机器人常驻 worker 的标签分隔符**不统一**：多数是点号（media.gc / qq.connection），
# 但 Bot/Resource.hs 里那个回收 worker 登记的是 "resource expiry" —— **空格**。
# 这里以前写死 resource\.expiry，于是它永远落不进 services：它没有 finishedAt，
# 启动满 5 分钟后就被算成「疑似卡住」，并且混进 running。
# 后果是仪表盘长期红字「疑似卡住 1 · 超过 5 分钟未结束」，健康分 issues 里
# 也多一条假的「有 1 个任务卡住超过 5 分钟」——错的数字看着精确，最危险。
#
# 常驻 worker 的完整名单（机器人源码里 withWorker 的字面量，共 5 处）：
#   qq.connection        media.gc        scheduler.worker
#   discord.gateway      resource expiry  ← 空格，就是上面那个
# 加新常驻服务前，重新数一遍，别只改这一处：
#   grep -rn 'withWorker' /opt/fm-cosmobot/source/cosmobot/lib/
# 这里 resource 用 [.\s] 两种分隔符都认；discord 也一并放进来
# （Discord 现在没配置、标签不会出现，但配了就同样是「永远不结束」的 worker）。
SERVICE_LABEL = re.compile(
    r"^(main\.|rpc|scheduler|message\.|qq|stream\.|media\.gc|resource[.\s]expiry"
    r"|discord\.|db\.|http|metrics|health|watchdog)",
    re.IGNORECASE,
)
NOISE_LABEL = re.compile(
    r"^(command|stdout|stderr|shell|exec|pty|spawn|pipe|log|trace|debug|flush)",
    re.IGNORECASE,
)
STUCK_AFTER_SECONDS = 5 * 60
# 只把最近这么多条带出中控；统计仍基于全量。
TASK_ENTRIES_LIMIT = 100
WORK_WINDOW_SECONDS = 24 * 3600


def parse_task_time(value) -> float:
    if not value:
        return 0.0
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return 0.0


def classify_task_entries(entries: list) -> dict:
    """Return honest counts. "Unfinished" is not the same as "running"."""
    services, noise, work = [], [], []
    for item in entries:
        if not isinstance(item, dict):
            continue
        label = str(item.get("label") or "")
        if SERVICE_LABEL.match(label):
            services.append(item)
        elif NOISE_LABEL.match(label):
            noise.append(item)
        else:
            work.append(item)

    now = time.time()
    busy = [item for item in work if not item.get("finishedAt")]
    stuck = [
        item for item in busy
        if (started := parse_task_time(item.get("startedAt")))
        and now - started > STUCK_AFTER_SECONDS
    ]
    recent = [
        item for item in work
        if (started := parse_task_time(item.get("startedAt")))
        and now - started <= WORK_WINDOW_SECONDS
    ]
    return {
        "total": len(entries),
        "services": len(services),
        "noise": len(noise),
        "running": len(busy),
        "stuck": len(stuck),
        "done_recent": len([item for item in recent if item.get("finishedAt")]),
        "failed_recent": len([item for item in recent if item.get("error")]),
    }


def config_state_from_snapshot(snapshot, domain_stats) -> dict:
    """Counts that actually mean something.

    Was: len(read_state()[name]) for name in COLLECTIONS — that counted the admin
    panel's own local collections, which are empty by default, so the dashboard
    always showed 群 0 / 人格 0 / 模型 0.
    """
    data = snapshot.get("data") if isinstance(snapshot, dict) else None
    data = data if isinstance(data, dict) else {}

    def size(key):
        value = data.get(key)
        return len(value) if isinstance(value, list) else 0

    groups = 0
    stats = domain_stats.get("data") if isinstance(domain_stats, dict) else None
    if isinstance(stats, dict):
        groups = int(stats.get("groups") or 0)
    personas = size("group_personas") + size("private_personas") + size("member_styles")
    return {
        "groups": groups,
        "personas": personas,
        "models": size("models") + size("image_models"),
        "triggers": size("triggers"),
    }


def observability_overview(query: dict) -> dict:
    """Collect independent component states; one outage must not abort the overview."""
    jobs = {
        "domain_health": lambda: fetch_domain("/health"),
        "domain_stats": lambda: fetch_domain("/stats"),
        "rpc_snapshot": lambda: fetch_rpc("config.snapshot"),
        "rpc_tasks": lambda: fetch_rpc("concurrency.list"),
    }
    results = {}
    with ThreadPoolExecutor(max_workers=len(jobs)) as executor:
        futures = {name: executor.submit(job) for name, job in jobs.items()}
        for name, future in futures.items():
            try:
                results[name] = future.result()
            except Exception as error:
                component = "rpc" if name.startswith("rpc_") else "domain"
                record_error(component, error)
                results[name] = {"ok": False, "error": sanitize_error(error)}
    domain_health = results["domain_health"]
    domain_stats = results["domain_stats"]
    rpc_snapshot = results["rpc_snapshot"]
    rpc_tasks = results["rpc_tasks"]
    task_data = rpc_tasks.get("data") if rpc_tasks.get("ok") else None
    entries = task_data.get("entries", []) if isinstance(task_data, dict) else (task_data if isinstance(task_data, list) else [])
    errors = [x for x in reversed(read_state()["recent_errors"]) if not _is_legacy_rpc_disabled(x)][:20]
    return {
        "ok": True,
        "generated_at": time.time(),
        "config_sync": config_sync_status(rpc_snapshot),
        "rpc": ({"ok": True, "disabled": True, "reason": "旧 Cosmobot RPC 未启用，现行 FM 不依赖"} if not RPC_ENABLED else {"ok": rpc_snapshot["ok"] and rpc_tasks["ok"], "reason": None if rpc_snapshot["ok"] and rpc_tasks["ok"] else (rpc_snapshot.get("error") or rpc_tasks.get("error"))}),
        "domain": {"ok": domain_health["ok"] and domain_stats["ok"], "reason": None if domain_health["ok"] and domain_stats["ok"] else (domain_health.get("error") or domain_stats.get("error"))},
        "domain_stats": domain_stats,
        # P2: running 以前是 len(entries)——那是全部条目数（实测 2343），
        # 而真正在跑的只有个位数。现在按标签分类后再统计。
        "tasks": {
            "ok": rpc_tasks["ok"] or not RPC_ENABLED,
            # 统计在全量上算，但只带出最近若干条。
            # 机器人这张表是只增不减的流水（实测每小时 +59 条），
            # 全量转发会让这个接口的响应随时间无限膨胀（现在已 567 KB）。
            **classify_task_entries(entries),
            "entries": entries[-TASK_ENTRIES_LIMIT:],
            "entries_total": len(entries),
            "reason": None if rpc_tasks["ok"] else rpc_tasks.get("error"),
        },
        "recent_errors": errors,
        "audit": filtered_audit(query),
        # P2: 以前这里是中控自己 state 文件的条目数，跟机器人和 domain 都无关，
        # 所以永远显示全零。改成从机器人配置快照与 domain 统计里算。
        "state": config_state_from_snapshot(rpc_snapshot, domain_stats),
        # P2: rpc_snapshot 本来就取到了，只是没放进返回。前端靠它显示真实的人格/模型。
        "snapshot": (rpc_snapshot.get("data") if rpc_snapshot.get("ok") else None),
    }


def health_score() -> dict:
    overview = observability_overview({})
    errors = overview.get("recent_errors", [])
    recent = [x for x in errors if time.time() - float(x.get("at", 0) or 0) <= 3600]
    domain_ok = bool(overview.get("domain", {}).get("ok"))
    rpc_ok = bool(overview.get("rpc", {}).get("ok"))
    sync = overview.get("config_sync", {})
    # P2: 以前只看 saved —— 只要存过版本就给满分，哪怕 applied 是假的。
    # 「后台显示的配置」与「机器人实际在跑的配置」不一致时不能算健康。
    config_points = 15 if (sync.get("saved") and sync.get("applied")) else 8 if sync.get("saved") else 0
    tasks_ok = overview.get("tasks", {}).get("ok")
    tasks_stuck = int(overview.get("tasks", {}).get("stuck") or 0)
    score = (30 if domain_ok else 0) + (25 if len(recent) <= 2 else 15 if len(recent) <= 10 else 0) + (20 if rpc_ok else 0) + config_points + (10 if tasks_ok else 0)
    issues = []
    if not domain_ok: issues.append({"issue":"FM Domain 离线","suggestion":"检查 Domain 容器和数据库连接。"})
    if RPC_ENABLED and not rpc_ok: issues.append({"issue":"Cosmobot RPC 不可用","suggestion":"检查 RPC 服务和令牌配置。"})
    if len(recent) > 2: issues.append({"issue":f"最近 1 小时有 {len(recent)} 条错误","suggestion":"查看运行状态和审计日志定位失败请求。"})
    if sync.get("saved") and not sync.get("applied"):
        issues.append({
            "issue": "后台保存的配置与机器人当前配置不一致",
            "suggestion": "到「设置 → 配置版本」比对，确认改动是否真的生效，必要时回滚。",
        })
    if tasks_stuck:
        issues.append({
            "issue": f"有 {tasks_stuck} 个任务卡住超过 5 分钟",
            "suggestion": "到仪表盘「机器人状态」查看并取消。",
        })
    return {"ok": True, "score": score, "issues": issues, "dimensions":{"service":30 if domain_ok else 0,"errors":25 if len(recent)<=2 else 15 if len(recent)<=10 else 0,"rpc":20 if rpc_ok else 0,"config":config_points,"processing":10 if tasks_ok else 0}}


def runtime_config_result(kind: str, payload: dict | None = None) -> dict:
    if kind not in {"persona", "trigger", "model", "image_model"}:
        return {"ok": False, "error": "运行时配置类型不存在。"}
    method = f"config.{kind}"
    params = payload or {"action": "status"}
    # P3-a: 这里以前直接 fetch_rpc()，把白名单整个绕过去了。
    # PUT/DELETE /api/runtime/config/{kind} 走的就是这个函数，所以
    # 「白名单里没放 config.persona」并不妨碍用它改人设。
    if not rpc_method_allowed(method) or not rpc_action_allowed(method, params):
        return {"ok": False, "error": f"该配置操作未被允许：{method}"}
    return fetch_rpc(method, params)


def safe_payload(payload: object) -> object:
    if isinstance(payload, dict):
        return {key: "[redacted]" if key.lower() in {"api_key", "token", "password"} else safe_payload(value) for key, value in payload.items()}
    if isinstance(payload, list):
        return [safe_payload(value) for value in payload]
    return payload


def config_diff(before: object, after: object, path: str = "") -> list[dict]:
    if isinstance(before, dict) and isinstance(after, dict):
        changes = []
        for key in sorted(set(before) | set(after)):
            child = f"{path}.{key}" if path else str(key)
            changes.extend(config_diff(before.get(key), after.get(key), child))
        return changes
    if isinstance(before, list) and isinstance(after, list):
        if before == after:
            return []
        return [{"path": path, "before": before, "after": after}]
    if before != after:
        return [{"path": path, "before": before, "after": after}]
    return []


def save_config_version(before: dict, after: dict, kind: str, payload: dict, actor: str) -> str | None:
    changes = config_diff(before, after)
    if not changes:
        return None
    version_id = f"cfg-{int(time.time() * 1000)}-{secrets.token_hex(3)}"
    state = read_state()
    state["config_versions"].append({
        "id": version_id,
        "at": time.time(),
        "actor": actor,
        "kind": kind,
        "operation": payload.get("action", "update"),
        "request": safe_payload(payload),
        "before": before,
        "after": after,
        "changes": changes,
    })
    state["config_versions"] = state["config_versions"][-VERSION_LIMIT:]
    write_state(state)
    return version_id


def snapshot_value(snapshot: dict, kind: str, request: dict) -> object:
    action = request.get("action")
    if kind == "persona":
        scope = request.get("scope")
        if scope == "private_default": return snapshot.get("private_default")
        if scope == "group_default": return snapshot.get("group_default")
        collection = {"private": "private_personas", "group": "group_personas", "member": "member_styles"}.get(scope)
        if collection:
            return next((item.get("content") for item in snapshot.get(collection, []) if str(item.get("id")) == str(request.get("id"))), None)
    if kind == "trigger":
        return next((item.get("config") for item in snapshot.get("triggers", []) if item.get("scope") == request.get("scope")), None)
    if kind == "model":
        return next((item for item in snapshot.get("models", []) if item.get("provider") == request.get("target") or item.get("model") == request.get("target")), None)
    if kind == "image_model":
        return next((item for item in snapshot.get("image_models", []) if item.get("provider") == request.get("target") or item.get("model") == request.get("target")), None)
    return None


def rollback_payload(version: dict) -> tuple[str, dict] | tuple[None, str]:
    kind = version.get("kind")
    request = version.get("request") or {}
    before = version.get("before") or {}
    if kind == "persona":
        content = snapshot_value(before, kind, request)
        payload = dict(request)
        payload["action"] = "clear" if content is None else "set"
        if content is not None:
            payload["content"] = content
        return "persona", payload
    if kind == "trigger":
        config = snapshot_value(before, kind, request)
        if config is None:
            return "trigger", {"action": "clear", "scope": request.get("scope", "")}
        return "trigger", {"action": "set", "scope": request.get("scope", ""), "modes": config.get("modes", []), "keywords": config.get("keywords", [])}
    if kind in {"model", "image_model"}:
        action = request.get("action")
        if action in {"switch", "reset"}:
            collection = "image_models" if kind == "image_model" else "models"
            previous = next((item for item in before.get(collection, []) if item.get("current")), None)
            if previous and previous.get("provider"):
                return "model", {"action": "switch", "target": previous["provider"]}
            return None, "回滚模型选择失败：版本中没有可恢复的当前模型。"
        return None, "模型配置变更的版本不保存 API Key，无法安全完整恢复；当前版本仍保留，可手动修复。"
    return None, "不支持的配置版本类型。"


def validate_item(item: object) -> tuple[dict | None, str | None]:
    if not isinstance(item, dict):
        return None, "请求体必须是 JSON 对象。"
    item_id = str(item.get("id", "")).strip()
    if not item_id:
        return None, "请求体必须包含非空 id。"
    clean = dict(item)
    clean["id"] = item_id
    clean["updated_at"] = time.time()
    return clean, None



# ==================== 只读聚合工具 ====================

def _read_text(path: str, limit: int = 4096) -> str:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            return handle.read(limit)
    except OSError:
        return ""


def _parse_toml_scalars(text: str) -> dict:
    """按 section 取值：聊天模型要取 [llm.chat_provider.*] 那段，别抓到生图模型。"""
    wanted = ("model", "reasoning_effort", "agent_max_turns",
              "recent_chat_context_max_chars", "recent_chat_context_limit",
              "system_prompt", "command", "name")
    values = {}
    section = ""
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("[") and stripped.endswith("]"):
            section = stripped[1:-1].strip()
            continue
        if "=" not in stripped:
            continue
        key, _, raw = stripped.partition("=")
        key = key.strip()
        raw = raw.strip()
        if raw.startswith('"') and raw.endswith('"'):
            raw = raw[1:-1]
        if key not in wanted:
            continue
        # 聊天模型只在 llm.chat_provider.* 段里生效；image_provider 的 model 不要覆盖
        if key == "model" and not section.startswith("llm.chat_provider"):
            continue
        if key == "reasoning_effort" and not section.startswith("llm.chat_provider"):
            continue
        values[key] = raw
    return values


def _sqlite_counts() -> dict:
    import sqlite3
    path = "/runtime/cosmobot.sqlite3"
    result = {"total": 0, "bot_messages": 0, "senders": 0, "last_at": "", "top_groups": []}
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
    except Exception:
        return result
    try:
        result["total"] = conn.execute("SELECT COUNT(*) FROM chat_log").fetchone()[0]
        result["bot_messages"] = conn.execute("SELECT COUNT(*) FROM chat_log WHERE is_bot=1").fetchone()[0]
        result["senders"] = conn.execute("SELECT COUNT(DISTINCT sender_id) FROM chat_log WHERE is_bot=0").fetchone()[0]
        row = conn.execute("SELECT MAX(recorded_at) FROM chat_log").fetchone()
        result["last_at"] = str(row[0])[:19] if row and row[0] else ""
        for chat_id, count in conn.execute(
            "SELECT chat_id, COUNT(*) c FROM chat_log GROUP BY chat_id ORDER BY c DESC LIMIT 5"
        ):
            result["top_groups"].append({"id": str(chat_id), "count": count})
    except Exception:
        pass
    finally:
        conn.close()
    return result


NOW_CAPABILITIES = [
    "拟人模式（人设 / 分段气泡 / 打字节奏）",
    "群门控（不被@也能接话，续聊窗口 120s）",
    "主动发言（每天上限、静默时段、模型决定说不说）",
    "表情包（face→emoji、mface 图片）",
    "长任务预告（第一次调慢工具时一句）",
    "聊天记录全文搜索（chat_search，所有成员）",
    "成员反查（昵称/QQ → 全部曾用昵称）",
    "跟打文库（发一篇 / 继续 / 难度 / 计数）",
    "赛文成绩图（官网优先、成绩库兜底、宽图）",
    "积分/成绩统计（均速、键准、排行、曲线）",
    "番茄小说（书架、续读、跳章、单章成绩）",
    "记忆（persona / 成员风格 / 聊天记忆 / 便签）",
    "触发方式（prefix / mention / keyword / 名字 / 回复）",
    "部署锁与双会话协同（_session_bridge）",
]

NOW_COMMANDS = [
    "fm 看下我近一个月的群赛文成绩曲线",
    "fm 我的555有多少条",
    "fm 生图：一只橘猫",
    "fm 翻翻聊天记录有没有提过虎码",
    "fm 弘辰杰是谁",
    "fm 帮我查下今天有什么 AI 新闻",
]


_QUOTA_CACHE: dict = {"ts": 0.0, "data": None}
_IMG_CACHE: dict = {"ts": 0.0, "data": None}


def _deepseek_bar(ds_info: dict, bar_status) -> dict:
    """DeepSeek 余额条：按量计费没有总配额，条宽按明示刻度算真实比例。

    以 10（元/美元）为满格：0.61 元就是 6.1% 的短条 + danger，
    不再余额只要 >0 就画 100% 满格。余额未知时 pct 置空明说未知。
    """
    import re as _re_ds
    bal_text = str(ds_info.get("balance") or "")
    m = _re_ds.search(r"(\d+(?:\.\d+)?)", bal_text)
    bal = float(m.group(1)) if m else None
    if ds_info.get("status") == "exhausted" or bal == 0:
        return {"label": "DeepSeek", "pct": 0, "pct_text": bal_text or "0",
                "status": "danger", "countdown": ds_info.get("note") or "余额耗尽", "reset": ""}
    if bal is None or ds_info.get("status") != "ok":
        return {"label": "DeepSeek", "pct": None, "pct_text": bal_text or "未知",
                "status": "unknown", "countdown": ds_info.get("note") or "未知", "reset": ""}
    pct = round(min(100.0, bal / 10.0 * 100.0), 1)
    return {"label": "DeepSeek", "pct": pct, "pct_text": bal_text,
            "status": bar_status(pct),
            "countdown": f"{ds_info.get('note') or '官方账户余额'} · 以 10 为满格", "reset": ""}


def _collect_models_quota(force: bool = False) -> dict:
    """采集 Antigravity、Codex Plus 与 DeepSeek 实时额度状态（60 秒缓存，force 绕过）。"""
    if not force and _QUOTA_CACHE["data"] is not None and time.time() - _QUOTA_CACHE["ts"] < 60:
        return _QUOTA_CACHE["data"]
    data = _collect_models_quota_uncached(force)
    _QUOTA_CACHE.update(ts=time.time(), data=data)
    return data


def _collect_models_quota_uncached(force: bool = False) -> dict:
    import re as _re

    tok_stats = {}
    try:
        import api_v4 as v4
        tok_stats = v4.analytics_tokens(days=7) or {}
    except Exception:
        tok_stats = {}
    agy_ok, agy_model, agy_fb, agy_accs = False, "", {}, {}
    try:
        h = json.loads(urlopen(Request("http://172.20.0.1:18788/health"), timeout=4.0).read().decode("utf-8"))
        agy_ok = bool(h.get("ok"))
        agy_model = str(h.get("active_model") or "")
        agy_fb = h.get("fallback") or {}
        qs_f = "?force=1" if force else ""
        agy_accs = json.loads(urlopen(Request(f"http://172.20.0.1:18788/accounts/status{qs_f}"), timeout=14.0).read().decode("utf-8"))
    except Exception:
        pass
    cfg_txt = ""
    try:
        cfg_txt = Path("/opt/fmbot/legacy-runtime/config.toml").read_text(encoding="utf-8", errors="ignore") if Path("/opt/fmbot/legacy-runtime/config.toml").exists() else ""
        if not cfg_txt and Path("/runtime/config.toml").exists():
            cfg_txt = Path("/runtime/config.toml").read_text(encoding="utf-8", errors="ignore")
    except Exception:
        cfg_txt = ""
    codex_ok, codex_badge, codex_detail, codex_lines = False, "Plus 订阅", "Codex 桥接离线", []
    try:
        m_cx = _re.search(r"\[llm\.chat_provider\.fm-codex\][\s\S]{0,400}?api_key\s*=\s*\"([^\"]+)\"", cfg_txt)
        cx_key = m_cx.group(1) if m_cx else ""
        cx_headers = {"Authorization": "Bearer " + cx_key} if cx_key else {}
        mc = json.loads(urlopen(Request("http://172.20.0.1:18787/v1/model-config", headers=cx_headers), timeout=3.0).read().decode("utf-8"))
        codex_ok = bool(mc.get("ok"))
        if codex_ok:
            codex_detail = f"桥接在线 · {mc.get('model') or 'fm-codex'}-{mc.get('effort') or 'low'}"
        qt = json.loads(urlopen(Request("http://172.20.0.1:18787/v1/codex/quota", headers=cx_headers), timeout=8.0).read().decode("utf-8"))
        if isinstance(qt.get("fields"), list):  # available=false 表示额度耗尽，fields 仍含重置时间，必须透传
            codex_lines = [f"{f[0]}：{f[1]}" for f in qt["fields"] if isinstance(f, list) and len(f) >= 2]
            if codex_lines:
                codex_badge = "Plus 额度"
    except Exception:
        pass
    ds_info = {"status": "unknown", "balance": "", "note": "未检测到 DeepSeek Key"}
    try:
        m_ds = _re.search(r"\[llm\.chat_provider\.deepseek[^\]]*\][\s\S]{0,400}?api_key\s*=\s*\"([^\"]+)\"", cfg_txt)
        if m_ds:
            try:
                ds_req = Request("https://api.deepseek.com/user/balance", headers={"Authorization": "Bearer " + m_ds.group(1)})
                ds_res = json.loads(urlopen(ds_req, timeout=5.0).read().decode("utf-8"))
                infos = ds_res.get("balance_infos") or []
                bal = ", ".join(f"{x.get('total_balance')} {x.get('currency')}" for x in infos if x.get("total_balance") is not None)
                ds_info = {"status": "ok" if ds_res.get("is_available") else "exhausted", "balance": bal or "0", "note": "官方账户余额"}
            except HTTPError as he:
                ds_info = {"status": "invalid", "balance": "", "note": f"Key 无效或已失效 (HTTP {he.code})"}
            except Exception as ex:
                ds_info = {"status": "error", "balance": "", "note": f"查询失败: {ex}"}
    except Exception:
        pass
    acc_list = agy_accs.get("accounts") or []
    acc_ready = len([a for a in acc_list if a.get("logged_in")])
    agy_lines = []
    account_cards = []
    cur_tier = str(agy_accs.get("current_tier") or agy_accs.get("primary") or "acc1")

    _qa = quota_alert_config()

    def _bar_status(pct_val):
        if pct_val is None:
            # pct 为空就是未知，不许当充足/满格展示。
            return "unknown"
        if pct_val < _qa["danger_pct"]:
            return "danger"
        if pct_val < _qa["warn_pct"]:
            return "warn"
        return "ok"

    for a in acc_list:
        if not a.get("logged_in"):
            continue
        q = a.get("quota") or {}
        short_id = "1号" if a.get("id") == "acc1" else "2号"
        email = str(q.get("email") or a.get("name") or short_id)
        email_tag = f" ({email.split('@')[0]})" if "@" in email else ""
        gem_p = q.get("gemini_pct")
        gem_k = q.get("gemini_kind") or "额度"
        rst_bj = str(q.get("reset_bj") or "")
        cd_str = str(q.get("countdown") or "")
        g5_pct = q.get("gemini_5h_pct")
        gw_pct = q.get("gemini_weekly_pct")
        if g5_pct is not None or gw_pct is not None:
            g5_dis = bool(q.get("gemini_5h_disabled"))
            g5_rst = str(q.get("gemini_5h_reset_bj") or "")
            g5_cd = str(q.get("gemini_5h_countdown") or "")
            gw_rst = str(q.get("gemini_weekly_reset_bj") or "")
            gw_cd = str(q.get("gemini_weekly_countdown") or "")
            agy_lines.append(
                f"{short_id}{email_tag}：5h额度 {('已受限' if g5_dis else (str(g5_pct) + '%' if g5_pct is not None else '未知'))}"
                f" · 周额度 {(str(gw_pct) + '%') if gw_pct is not None else '未知'}"
            )
            bars = [
                {
                    "label": "Gemini · 5h",
                    "pct": 0 if g5_dis else g5_pct,
                    "pct_text": "受限" if g5_dis else ("未知" if g5_pct is None else f"{g5_pct}%"),
                    "status": "danger" if g5_dis else _bar_status(g5_pct),
                    "countdown": g5_cd or "周期内",
                    "reset": g5_rst,
                },
                {
                    "label": "Gemini · 周配额",
                    "pct": gw_pct,
                    "pct_text": "未知" if gw_pct is None else f"{gw_pct}%",
                    "status": _bar_status(gw_pct),
                    "countdown": gw_cd or "周期内",
                    "reset": gw_rst,
                },
            ]
        elif gem_p is not None:
            rst_txt = f" ({rst_bj} 重置)" if rst_bj else ""
            if gem_k == "周额度":
                agy_lines.append(f"{short_id}{email_tag}：5h额度 未知 · 周额度 {gem_p}%{rst_txt}")
                bars = [
                    {"label": "Gemini · 5h", "pct": None, "pct_text": "未知", "status": "unknown", "countdown": "未上报", "reset": ""},
                    {"label": "Gemini · 周配额", "pct": gem_p, "pct_text": f"{gem_p}%", "status": _bar_status(gem_p), "countdown": cd_str or "周期内", "reset": rst_bj},
                ]
            else:
                agy_lines.append(f"{short_id}{email_tag}：5h额度 {gem_p}%{rst_txt} · 周额度 未知")
                bars = [
                    {"label": "Gemini · 5h", "pct": gem_p, "pct_text": f"{gem_p}%", "status": _bar_status(gem_p), "countdown": cd_str or "周期内", "reset": rst_bj},
                    {"label": "Gemini · 周配额", "pct": None, "pct_text": "未知", "status": "unknown", "countdown": "未上报", "reset": ""},
                ]
        elif q.get("limited"):
            rst = f" · 预计 {q['reset_hint']} 后恢复" if q.get("reset_hint") else ""
            agy_lines.append(f"{short_id}{email_tag}：已限流{rst}")
            bars = [
                {"label": "Gemini · 5h", "pct": 0, "pct_text": "0%", "status": "danger", "countdown": str(q.get("reset_hint") or "限流中"), "reset": ""},
                {"label": "Gemini · 周配额", "pct": None, "pct_text": "未知", "status": "unknown", "countdown": "-", "reset": ""},
            ]
        else:
            agy_lines.append(f"{short_id}{email_tag}：正常可用（额度未知）")
            bars = [
                {"label": "Gemini · 5h", "pct": None, "pct_text": "未知", "status": "unknown", "countdown": "正常可用", "reset": ""},
                {"label": "Gemini · 周配额", "pct": None, "pct_text": "未知", "status": "unknown", "countdown": "正常可用", "reset": ""},
            ]
        account_cards.append({
            "id": f"agy_{a.get('id')}",
            "title": email,
            "subtitle": f"Antigravity {short_id} · {agy_model or 'gemini'}",
            "tier": "G1-PRO-TIER",
            "is_current": (a.get("id") == cur_tier) and not agy_fb.get("active"),
            "bars": bars,
        })
    if agy_fb.get("active"):
        agy_lines.append(f"当前接力中：{agy_fb.get('tier') or agy_fb.get('target')}")

    # Codex 当前无订阅（2026-12-29 用户明说）：桥接仍可能上报旧额度百分比，
    # 不能当真实可用额度画满格。卡片降级展示：pct 置空明说无订阅，
    # 桥接原始行只留在 channels 明细里供参考。
    codex_bars = []
    for cln in codex_lines:
        lbl = "Codex · 5h" if "5 小时" in cln else ("Codex · 7天" if "7 天" in cln else "Codex")
        m_pct = _re.search(r"(\d+(?:\.\d+)?)%", cln)
        pct_v = float(m_pct.group(1)) if m_pct else None
        m_rst = _re.search(r"(\d{2}-\d{2}\s+\d{2}:\d{2})", cln)
        rst_s = m_rst.group(1) if m_rst else ""
        cd_s = ""
        if rst_s:
            try:
                import datetime as _dt_mod
                now_bj = _dt_mod.datetime.utcnow() + _dt_mod.timedelta(hours=8)
                t_dt = _dt_mod.datetime.strptime(f"{now_bj.year}-{rst_s}", "%Y-%m-%d %H:%M")
                if (t_dt - now_bj).total_seconds() < -86400 * 30:
                    t_dt = t_dt.replace(year=now_bj.year + 1)
                secs = max(0, int((t_dt - now_bj).total_seconds()))
                dl, rem = divmod(secs, 86400)
                hl, rem = divmod(rem, 3600)
                ml = rem // 60
                cd_s = f"{dl}d {hl}h" if dl > 0 else (f"{hl}h {ml}m" if hl > 0 else f"{ml}m")
            except Exception:
                cd_s = rst_s
        codex_bars.append({
            "label": lbl,
            "pct": None,
            "pct_text": "无订阅",
            "status": "unknown",
            "countdown": "无订阅 · 降级展示",
            "reset": "",
            "bridge_pct": pct_v,
        })
    if not codex_bars:
        codex_bars = [{"label": "Codex 状态", "pct": None, "pct_text": "无订阅", "status": "unknown",
                       "countdown": ("桥接在线" if codex_ok else "桥接离线") + " · 无订阅 · 降级展示", "reset": ""}]
    account_cards.append({
        "id": "codex_plus",
        "title": "Codex (GPT) · 无订阅",
        "subtitle": codex_detail + " · 无订阅，降级展示（接力保留，不计入可用额度）",
        "tier": "无订阅",
        "degraded": True,
        "subscription": "none",
        "is_current": bool(agy_fb.get("active") and "codex" in str(agy_fb.get("target") or "").lower()),
        "bars": codex_bars,
    })

    tv_list = _collect_tavily_quota()
    ok_tv = [x for x in tv_list if x.get("ok")]
    tv_rem = sum(x["remaining"] for x in ok_tv)
    tv_lim = sum(x["limit"] for x in ok_tv)
    tv_pct = round(tv_rem * 100.0 / tv_lim, 1) if tv_lim else 0.0
    if not ok_tv and any(x.get("rate_limited") for x in tv_list):
        tv_bar = {"label": "Tavily 双号", "pct": None, "pct_text": "未知（查询限流）", "status": "unknown", "countdown": f"{len(tv_list)} 个账号 · 5分后重查", "reset": "每月1日重置"}
    elif not ok_tv or not tv_lim:
        tv_bar = {"label": "Tavily 双号", "pct": None, "pct_text": "未知", "status": "unknown", "countdown": f"{len(tv_list)} 个账号 · 查询失败", "reset": "每月1日重置"}
    else:
        tv_cd = f"{len(tv_list)} 个账号 · 缓存" if any(x.get("stale") for x in ok_tv) else f"{len(tv_list)} 个账号"
        tv_bar = {"label": "Tavily 双号", "pct": tv_pct, "pct_text": f"{tv_rem}/{tv_lim}", "status": _bar_status(tv_pct), "countdown": tv_cd, "reset": "每月1日重置"}
    account_cards.append({
        "id": "api_and_search",
        "title": "API 余额与搜索池",
        "subtitle": f"近7天 {((tok_stats.get('tokens') or {}).get('total', 0) / 10000):.1f} 万 Tokens · {tok_stats.get('turns', 0)} 轮",
        "tier": ds_info["balance"] or "API",
        "is_current": False,
        "bars": [
            tv_bar,
            _deepseek_bar(ds_info, _bar_status),
        ],
    })
    return {
        "fallback": agy_fb,
        "quota_alert": quota_alert_config(),
        "account_cards": account_cards,
        "analytics_7d": {
            "turns": tok_stats.get("turns", 0),
            "total_tokens": (tok_stats.get("tokens") or {}).get("total", 0),
            "cached_ratio": (tok_stats.get("tokens") or {}).get("cached_ratio", 0),
            "today_tokens": ((tok_stats.get("daily") or [{}])[-1]).get("total", 0),
            "today_turns": ((tok_stats.get("daily") or [{}])[-1]).get("turns", 0),
        },
        "channels": [
            {"id": "antigravity", "name": "Antigravity 订阅", "ok": agy_ok, "badge": f"{acc_ready} 号在线" if agy_ok else "离线", "detail": f"桥接在线 · {agy_model}" if agy_ok else "桥接离线", "lines": agy_lines, "note": "实时查询 daily-cloudcode-pa 配额"},
            {"id": "codex", "name": "Codex (GPT) · 无订阅", "ok": codex_ok, "badge": "无订阅", "detail": codex_detail + " · 无订阅，降级展示", "lines": codex_lines, "note": "无订阅：桥接上报的旧额度百分比不计入可用额度，仅供参考"},
            {"id": "deepseek", "name": "DeepSeek API", "ok": ds_info["status"] == "ok", "badge": ds_info["balance"] or "按量计费", "detail": ds_info["note"], "lines": [], "note": "实时查询 api.deepseek.com/user/balance"},
        ],
    }


def _test_image_provider(provider_name: str = "") -> dict:
    """对指定（或当前主力）生图通道发极简测试请求，返回耗时与成败状态。"""
    import base64 as _b64
    rt_dir = Path("/runtime") if Path("/runtime/config.toml").exists() else Path("/opt/fmbot/legacy-runtime")
    cfg_p = rt_dir / "config.toml"
    parsed = tomllib.loads(cfg_p.read_text(encoding="utf-8", errors="ignore")) if cfg_p.exists() else {}
    llm_sec = parsed.get("llm") if isinstance(parsed.get("llm"), dict) else {}
    img_map = dict(llm_sec.get("image_provider") or {})
    try:
        _ov = json.loads(Path("/data/image-providers-override.json").read_text(encoding="utf-8"))
        if isinstance(_ov, dict):
            for _k, _v in _ov.items():
                if isinstance(_v, dict):
                    img_map[_k] = {**(img_map.get(_k) or {}), **_v}
    except Exception:
        pass
    target = (provider_name or "").strip()
    if not target:
        for d in (Path("/data"), rt_dir):
            f = d / "image-model-selection"
            if f.exists() and f.read_text(encoding="utf-8", errors="ignore").strip():
                target = f.read_text(encoding="utf-8", errors="ignore").strip()
                break
    prof = img_map.get(target)
    if not isinstance(prof, dict):
        return {"ok": False, "provider": target, "error": f"未找到生图通道：{target}"}
    base_url = str(prof.get("base_url") or "").rstrip("/")
    model = str(prof.get("model") or "")
    key = str(prof.get("api_key") or "")
    if not base_url:
        return {"ok": False, "provider": target, "model": model, "error": "缺少 base_url"}
    url = base_url + ("/images/generations" if base_url.endswith("/v1") else "/v1/images/generations")
    timeout_s = 120.0 if target == "Codex" else 45.0
    headers = {"Content-Type": "application/json", "User-Agent": "fm-admin/1.0"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    t0 = time.monotonic()
    try:
        req = Request(
            url,
            data=json.dumps({"model": model, "prompt": "a tiny minimal white cat icon", "n": 1, "size": "1024x1024"}).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        with urlopen(req, timeout=timeout_s) as resp:
            body = json.loads(resp.read().decode("utf-8", errors="ignore") or "{}")
        elapsed_ms = int((time.monotonic() - t0) * 1000)
        d0 = (body.get("data") or [{}])[0] if isinstance(body.get("data"), list) and body.get("data") else {}
        b64_s = str(d0.get("b64_json") or "") if isinstance(d0, dict) else ""
        img_u = str((d0.get("url") if isinstance(d0, dict) else "") or body.get("url") or "")
        n_bytes = len(_b64.b64decode(b64_s)) if b64_s else 0
        if not n_bytes and not img_u:
            return {"ok": False, "provider": target, "model": model, "elapsed_ms": elapsed_ms, "error": "返回体不含图片数据"}
        return {"ok": True, "provider": target, "model": model, "elapsed_ms": elapsed_ms, "bytes": n_bytes, "has_url": bool(img_u)}
    except Exception as exc:
        elapsed_ms = int((time.monotonic() - t0) * 1000)
        return {"ok": False, "provider": target, "model": model, "elapsed_ms": elapsed_ms, "error": str(exc)[:220]}


def _collect_image_providers_quota() -> dict:
    """采集所有生图通道配置及实时余额（60 秒缓存，切换/保存时失效）。"""
    if _IMG_CACHE["data"] is not None and time.time() - _IMG_CACHE["ts"] < 60:
        return _IMG_CACHE["data"]
    data = _collect_image_providers_quota_uncached()
    _IMG_CACHE.update(ts=time.time(), data=data)
    return data


def _collect_image_providers_quota_uncached() -> dict:
    import tomllib as _tomllib

    rt_dir = Path("/runtime") if Path("/runtime/config.toml").exists() else Path("/opt/fmbot/legacy-runtime")
    cfg_p = rt_dir / "config.toml"
    parsed = _tomllib.loads(cfg_p.read_text(encoding="utf-8", errors="ignore")) if cfg_p.exists() else {}
    llm_sec = parsed.get("llm") if isinstance(parsed.get("llm"), dict) else {}
    img_map = llm_sec.get("image_provider") if isinstance(llm_sec.get("image_provider"), dict) else {}
    def _sel(name):
        for d in (Path("/data"), rt_dir):
            f = d / name
            if f.exists():
                v = f.read_text(encoding="utf-8", errors="ignore").strip()
                if v:
                    return v
        return ""
    cur_sel = _sel("image-model-selection") or str(llm_sec.get("image") or "")
    fb_sel = _sel("image-fallback-selection")
    # 后台保存的生图通道覆盖（/runtime 只读，覆盖存 /data）
    try:
        _ov = json.loads(Path("/data/image-providers-override.json").read_text(encoding="utf-8"))
        if isinstance(_ov, dict):
            for _k, _v in _ov.items():
                if isinstance(_v, dict):
                    img_map[_k] = {**(img_map.get(_k) or {}), **_v}
    except Exception:
        pass
    items = []
    for name in sorted(img_map.keys()):
        prof = img_map.get(name) if isinstance(img_map.get(name), dict) else {}
        key_raw = str(prof.get("api_key") or "")
        b_url = str(prof.get("base_url") or "")
        quota_text = ""
        if name == "Codex":
            quota_text = "复用 Codex Plus 订阅额度"
        elif name == "Gemini":
            quota_text = "复用 Antigravity 订阅额度"
        elif b_url.startswith("https://") and key_raw:
            root_url = b_url.rstrip("/")
            if root_url.endswith("/v1"):
                root_url = root_url[:-3]
            h_req = {"Authorization": "Bearer " + key_raw, "User-Agent": "Mozilla/5.0"}
            try:
                sub_r = json.loads(urlopen(Request(root_url + "/v1/dashboard/billing/subscription", headers=h_req), timeout=4.0).read().decode("utf-8"))
                hard = sub_r.get("hard_limit_usd")
                if isinstance(hard, (int, float)):
                    try:
                        usg_r = json.loads(urlopen(Request(root_url + "/v1/dashboard/billing/usage", headers=h_req), timeout=4.0).read().decode("utf-8"))
                        used_usd = float(usg_r.get("total_usage") or 0.0) / 100.0
                        rem_usd = max(0.0, float(hard) - used_usd)
                        quota_text = f"剩余 ${rem_usd:.2f}（已用 ${used_usd:.2f} / 总额 ${float(hard):.2f}）"
                    except Exception:
                        quota_text = f"总额度 ${float(hard):.2f}"
            except Exception:
                try:
                    u_r = json.loads(urlopen(Request(root_url + "/v1/usage", headers=h_req), timeout=4.0).read().decode("utf-8"))
                    if isinstance(u_r.get("balance"), (int, float)):
                        quota_text = f"余额 ${float(u_r['balance']):.2f}"
                    else:
                        quota_text = "未开放 API 余额查询"
                except Exception:
                    quota_text = "未开放 API 余额查询"
        items.append({
            "provider": name,
            "model": str(prof.get("model") or ""),
            "base_url": b_url,
            "protocol": str(prof.get("protocol") or ""),
            "can_generate": bool(prof.get("can_generate", True)),
            "can_edit": bool(prof.get("can_edit", True)),
            "timeout": int(prof.get("timeout") or 180),
            "api_key_configured": bool(key_raw),
            "api_key_masked": (key_raw[:6] + "..." + key_raw[-4:]) if len(key_raw) > 10 else ("***" if key_raw else ""),
            "quota_text": quota_text,
            "current": name == cur_sel,
            "fallback": name == fb_sel,
        })
    order: list[str] = []
    for _n in (cur_sel, fb_sel, "Gemini", "BCF", "WeiLai", "Codex", *sorted(img_map.keys())):
        if _n and _n not in order and _n in img_map:
            order.append(_n)
    chain = [
        {
            "rank": idx + 1,
            "provider": _n,
            "model": str((img_map.get(_n) or {}).get("model") or ""),
            "timeout_s": 120 if _n == "Codex" else 45,
        }
        for idx, _n in enumerate(order)
    ]
    chat_tiers = {"smart": "gemini-4-neon-medium", "deep": "gemini-4-neon-high", "fast": "gemini-4-hydrogen-low"}
    try:
        import sqlite3 as _sq3
        _fdb = os.environ.get("FM_ACTIVE_BOT_DB", "/fmbot-data/fmbot.db")
        if os.path.isfile(_fdb):
            _conn = _sq3.connect(f"file:{_fdb}?mode=ro&immutable=1", uri=True, timeout=3)
            try:
                _row = _conn.execute("SELECT value FROM kv_state WHERE key='model_catalog:v1'").fetchone()
            finally:
                _conn.close()
            if _row and _row[0]:
                _cat = json.loads(_row[0])
                _sel_id = str((_cat.get("selected") or {}).get("smart") or "")
                _prof = (_cat.get("profiles") or {}).get(_sel_id) or {}
                _sm = str(_prof.get("model") or "").strip()
                if _sm:
                    chat_tiers["smart"] = _sm
                    if _sm.endswith("-medium"):
                        chat_tiers["deep"] = _sm[:-len("-medium")] + "-high"
                    elif _sm.endswith("-low"):
                        chat_tiers["deep"] = _sm[:-len("-low")] + "-high"
                    else:
                        chat_tiers["deep"] = _sm
                _fid = str((_cat.get("selected") or {}).get("fast") or "")
                _fprof = (_cat.get("profiles") or {}).get(_fid) or {}
                if _fprof.get("model"):
                    chat_tiers["fast"] = str(_fprof["model"])
    except Exception:
        pass
    return {"current": cur_sel, "fallback": fb_sel, "items": items, "chain": chain, "chat_tiers": chat_tiers}


_TAVILY_QUOTA_CACHE: dict = {"ts": 0.0, "cooldown_until": 0.0, "items": []}
_TAVILY_CACHE_FILE = Path("/data/tavily-quota-cache.json")


def _collect_tavily_quota(force: bool = False) -> list[dict]:
    """读取 tavily-keys.json 与 config.toml 中所有 Tavily Key，带 10 分钟缓存与 429 限流退避回退。"""
    import re as _re

    now = time.time()
    if not force and _TAVILY_QUOTA_CACHE.get("items"):
        if now - float(_TAVILY_QUOTA_CACHE.get("ts") or 0.0) < 600.0 or now < float(_TAVILY_QUOTA_CACHE.get("cooldown_until") or 0.0):
            return list(_TAVILY_QUOTA_CACHE["items"])

    disk_items: dict[str, dict] = {}
    if _TAVILY_CACHE_FILE.exists():
        try:
            raw_c = json.loads(_TAVILY_CACHE_FILE.read_text(encoding="utf-8", errors="ignore"))
            if isinstance(raw_c, dict) and isinstance(raw_c.get("by_idx"), dict):
                disk_items = raw_c["by_idx"]
        except Exception:
            pass

    if not force and disk_items:
        fresh_disk = [v for v in disk_items.values() if now - float(v.get("ts") or 0.0) < 600.0]
        if len(fresh_disk) == len(disk_items) and fresh_disk:
            _TAVILY_QUOTA_CACHE["ts"] = max(float(v.get("ts") or 0.0) for v in fresh_disk)
            _TAVILY_QUOTA_CACHE["items"] = fresh_disk
            return list(fresh_disk)

    keys: list[str] = []
    for p_str in ("/runtime/tavily-keys.json", "/opt/fmbot/legacy-runtime/tavily-keys.json"):
        p = Path(p_str)
        if p.exists():
            try:
                obj = json.loads(p.read_text(encoding="utf-8", errors="ignore"))
                for k in obj.get("keys") or []:
                    ks = str(k or "").strip()
                    if ks and ks not in keys:
                        keys.append(ks)
            except Exception:
                pass
    if not keys:
        for p_str in ("/runtime/config.toml", "/opt/fmbot/legacy-runtime/config.toml"):
            p = Path(p_str)
            if p.exists():
                m = _re.search(r'tavily_api_key\s*=\s*"([^"]+)"', p.read_text(encoding="utf-8", errors="ignore"))
                if m and m.group(1).strip() not in keys:
                    keys.append(m.group(1).strip())
                break
    out = []
    hit_rate_limit = False
    any_fresh = False
    for idx, key in enumerate(keys, 1):
        try:
            req = Request("https://api.tavily.com/usage", headers={"Authorization": "Bearer " + key})
            res = json.loads(urlopen(req, timeout=5.0).read().decode("utf-8"))
            acc = res.get("account") or {}
            used = int(acc.get("plan_usage") or 0)
            limit = int(acc.get("plan_limit") or 0)
            rem = max(0, limit - used) if limit else 0
            item = {"idx": idx, "ok": True, "used": used, "limit": limit, "remaining": rem, "plan": str(acc.get("current_plan") or "Researcher"), "ts": now}
            out.append(item)
            disk_items[str(idx)] = item
            any_fresh = True
        except Exception as ex:
            err_s = str(ex)
            is_rl = "429" in err_s or "too many" in err_s.lower()
            if is_rl:
                hit_rate_limit = True
            prev = disk_items.get(str(idx))
            if isinstance(prev, dict) and prev.get("limit"):
                out.append({**prev, "ok": True, "cached": True, "stale": True, "error": err_s})
            else:
                out.append({"idx": idx, "ok": False, "used": 0, "limit": 0, "remaining": 0, "rate_limited": is_rl, "error": err_s})
    if any_fresh and _TAVILY_CACHE_FILE.parent.exists():
        try:
            _TAVILY_CACHE_FILE.write_text(json.dumps({"by_idx": disk_items, "updated_at": now}, ensure_ascii=False), encoding="utf-8")
        except Exception:
            pass
    if hit_rate_limit:
        _TAVILY_QUOTA_CACHE["cooldown_until"] = now + 300.0
    _TAVILY_QUOTA_CACHE["ts"] = now
    _TAVILY_QUOTA_CACHE["items"] = out
    return out


def _format_quota_summary_text() -> str:
    """将所有套餐与生图通道实时额度整理为供机器人汇总回复的纯文本。"""
    q_data = _collect_models_quota()
    img_data = _collect_image_providers_quota()
    tv_list = _collect_tavily_quota()
    lines = ["【FM 全量套餐实时额度汇总】"]
    for ch in q_data.get("channels") or []:
        cid = ch.get("id")
        if cid == "antigravity":
            lines.append(f"- Antigravity 订阅（{ch.get('detail') or ch.get('badge')}）：")
            for ln in ch.get("lines") or ["暂无账号数据"]:
                lines.append(f"  · {ln}")
        elif cid == "codex":
            lines.append(f"- Codex (GPT) · 无订阅（{ch.get('detail') or ch.get('badge')}）：")
            for ln in ch.get("lines") or ["暂无额度数据"]:
                lines.append(f"  · {ln}")
        elif cid == "deepseek":
            bal = ch.get("badge") or ch.get("detail") or "未知"
            lines.append(f"- DeepSeek API：{bal}（{ch.get('detail') or ''}）")
    if tv_list:
        ok_tv = [x for x in tv_list if x.get("ok")]
        tot_rem = sum(x["remaining"] for x in ok_tv)
        tot_lim = sum(x["limit"] for x in ok_tv)
        tot_used = sum(x["used"] for x in ok_tv)
        detail_parts = [f"{x['idx']}号剩 {x['remaining']}/{x['limit']} 次" if x.get("ok") else f"{x['idx']}号查询失败" for x in tv_list]
        lines.append(f"- Tavily 搜索（共 {len(tv_list)} 个账号，以此为准）：合计剩余 {tot_rem}/{tot_lim} 次（已用 {tot_used} 次；" + "，".join(detail_parts) + "）")
    lines.append("- 生图通道额度：")
    for im in img_data.get("items") or []:
        role = "主用" if im.get("current") else ("备用" if im.get("fallback") else "备选")
        lines.append(f"  · {im.get('provider')} [{role}] ({im.get('model')}): {im.get('quota_text') or '未查询'}")
    return "\n".join(lines)


def _mask_session_id(session_id: object) -> str:
    text = str(session_id or "")
    return (text[:6] + "…" + text[-4:]) if len(text) > 12 else "***"


def list_admin_sessions(current: dict | None = None) -> dict:
    """GET /api/v2/sessions：当前后台登录会话（不含完整 session id）。"""
    now = time.time()
    current_id = str((current or {}).get("session_id") or "")
    with LOCK:
        rows = list(SESSIONS.items())
    items = []
    for session_id, session in rows:
        login_at = float(session.get("login_time") or 0)
        age = max(0.0, now - login_at) if login_at else None
        items.append({
            "session_id": _mask_session_id(session_id),
            "username": str(session.get("username") or ""),
            "is_admin": bool(session.get("is_admin")),
            "login_at": login_at,
            "login_at_text": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(login_at)) if login_at else "",
            "age_seconds": int(age) if age is not None else None,
            "remaining_seconds": max(0, int(SESSION_TTL - age)) if age is not None else None,
            "from_token": bool(session.get("token_id")),
            "current": bool(current_id and session_id == current_id),
        })
    items.sort(key=lambda item: (bool(item.get("current")), item.get("login_at") or 0), reverse=True)
    return {
        "sessions": items,
        "count": len(items),
        "ttl_seconds": SESSION_TTL,
        "now": now,
        "note": "session id 为脱敏后的值；后台 token 会话默认只读，is_admin=true 的自动化 token 才可写。",
    }


def list_admin_tokens() -> dict:
    """GET /api/v2/tokens：脱敏后的 token 列表（含 is_admin / 过期 / 禁用状态）。"""
    auth = read_auth()
    now = time.time()
    last_used_by_token: dict[str, float] = {}
    with LOCK:
        for sess in SESSIONS.values():
            tid = str(sess.get("token_id") or "")
            lt = float(sess.get("login_time") or 0)
            if tid and lt > last_used_by_token.get(tid, 0):
                last_used_by_token[tid] = lt
    items = []
    for token in auth.get("tokens", []) or []:
        masked = masked_token(token)
        expires = token.get("expires_at")
        try:
            expires_value = float(expires) if expires else None
        except (TypeError, ValueError):
            expires_value = None
        revoked_at = token.get("revoked_at")
        try:
            revoked_value = float(revoked_at) if revoked_at else None
        except (TypeError, ValueError):
            revoked_value = None
        items.append({
            **masked,
            "is_admin": bool(token.get("is_admin", False)),
            "enabled": bool(token.get("enabled", True)),
            "expired": bool(expires_value and expires_value <= now),
            "expires_at": expires_value,
            "expires_at_text": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(expires_value)) if expires_value else "",
            "revoked_at_text": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(revoked_value)) if revoked_value else "",
            "last_used_at": max(float(token.get("last_used_at") or 0), last_used_by_token.get(str(token.get("id")), 0)) or None,
            "last_used_text": time.strftime("%Y-%m-%d %H:%M", time.localtime(max(float(token.get("last_used_at") or 0), last_used_by_token.get(str(token.get("id")), 0)))) if max(float(token.get("last_used_at") or 0), last_used_by_token.get(str(token.get("id")), 0)) else "",
        })
    items.sort(key=lambda item: float(item.get("created_at") or 0), reverse=True)
    return {
        "tokens": items,
        "count": len(items),
        "enabled_count": sum(1 for item in items if item["enabled"] and not item["expired"]),
        "admin_count": sum(1 for item in items if item["is_admin"] and item["enabled"] and not item["expired"]),
        "now": now,
        "note": "token 值只显示首尾各 4 位；撤销=置 enabled=false 并踢掉用该 token 登录的会话。",
    }


def revoke_admin_token(token_id: object) -> dict | None:
    """撤销（禁用）一个后台 token；不存在返回 None。"""
    tid = str(token_id or "").strip()
    if not tid:
        return None
    auth = read_auth()
    target = next((token for token in (auth.get("tokens") or []) if str(token.get("id")) == tid), None)
    if target is None:
        return None
    target["enabled"] = False
    target["revoked_at"] = time.time()
    write_auth(auth)
    dropped = 0
    with LOCK:
        for session_id, session in list(SESSIONS.items()):
            if str(session.get("token_id") or "") == tid:
                SESSIONS.pop(session_id, None)
                dropped += 1
        if dropped:
            _save_sessions()
    return {
        "id": tid,
        "name": str(target.get("name") or ""),
        "is_admin": bool(target.get("is_admin", False)),
        "revoked": True,
        "enabled": False,
        "revoked_at": int(time.time()),
        "sessions_dropped": dropped,
    }


# ── QA P2-4：静态资源 gzip 缓存（按 路径+mtime+size 失效，避免每次请求重复压缩）──
_STATIC_GZIP_CACHE: dict[str, tuple[float, int, bytes]] = {}
_STATIC_GZIP_LOCK = threading.RLock()
_STATIC_GZIP_MAX = 32


def _static_payload(path: str, mtime: float, size: int, body: bytes) -> tuple[bytes, str]:
    """返回 (要发送的字节, 编码)；命中缓存直接给 gzip 后的字节。"""
    with _STATIC_GZIP_LOCK:
        entry = _STATIC_GZIP_CACHE.get(path)
        if entry and entry[0] == mtime and entry[1] == size:
            return entry[2], "gzip"
    compressed = gzip.compress(body, 6)
    with _STATIC_GZIP_LOCK:
        if len(_STATIC_GZIP_CACHE) >= _STATIC_GZIP_MAX and path not in _STATIC_GZIP_CACHE:
            _STATIC_GZIP_CACHE.clear()
        _STATIC_GZIP_CACHE[path] = (mtime, size, compressed)
    return compressed, "gzip"


# ── QA P2-8：domain 群清单缓存（判断“群是否存在”，避免未知群被当成在线）──
_KNOWN_GROUPS_CACHE: dict[str, Any] = {"at": 0.0, "ids": set()}
_KNOWN_GROUPS_LOCK = threading.RLock()


def _known_group_ids(domain) -> set[str]:
    """domain /groups 里的群号集合（300s 缓存；失败时沿用上次结果）。"""
    now = time.time()
    with _KNOWN_GROUPS_LOCK:
        cached = set(_KNOWN_GROUPS_CACHE.get("ids") or set())
        if cached and now - float(_KNOWN_GROUPS_CACHE.get("at") or 0) < 300:
            return cached
    ids: set[str] = set()
    try:
        result = domain("/groups") or {}
    except Exception:  # noqa: BLE001
        result = {}
    items = result.get("data") if isinstance(result, dict) else result
    if isinstance(items, dict):
        items = items.get("groups") or items.get("data") or []
    for group in items if isinstance(items, list) else []:
        if not isinstance(group, dict):
            continue
        group_id = str(group.get("group_id") or group.get("id") or "").strip()
        if group_id:
            ids.add(group_id)
    with _KNOWN_GROUPS_LOCK:
        if ids:
            _KNOWN_GROUPS_CACHE["ids"] = ids
            _KNOWN_GROUPS_CACHE["at"] = now
        return set(_KNOWN_GROUPS_CACHE.get("ids") or set())


def domain_proxy_get(path: object, extra_query: str = "") -> dict:
    """GET /api/v2/domain?path=：通用只读 domain 代理（白名单前缀，仅 GET）。

    兼容两种写法：
      /api/v2/domain?path=/library/list&limit=2      （query 走独立参数）
      /api/v2/domain?path=/library/list%3Flimit%3D2  （query 塞在 path 里）
    """
    import api_v2 as v2module
    rel = str(path or "").strip()
    if not rel:
        raise ValueError("缺少 path 参数（例如 /stats、/novel/stats）")
    rel, _, embedded = rel.partition("?")
    if not rel.startswith("/"):
        rel = "/" + rel
    if ".." in rel or "//" in rel:
        raise ValueError("非法 path：" + rel)
    allowed = any(rel == prefix.rstrip("/") or rel.startswith(prefix)
                  for prefix in v2module.DOMAIN_PROXY_ALLOW)
    if not allowed:
        raise PermissionError("path 不在只读 domain 代理白名单内：" + rel)
    combined_query = "&".join(part for part in (extra_query, embedded) if part)
    result = fetch_domain(rel, combined_query)
    if not isinstance(result, dict) or not result.get("ok"):
        error = str(result.get("error") or "") if isinstance(result, dict) else ""
        raise RuntimeError("fm-domain 请求失败：" + (error or "未知错误"))
    data = result.get("data")
    return {"path": rel, "query": combined_query, "source": "domain", "data": data,
            "count": len(data) if isinstance(data, (list, dict)) else None}


# 自检环节逐个 HTTP 探测的接口清单：(名称, path, 是否必需)
SELFTEST_HTTP_ROUTES: list[tuple[str, str, bool]] = [
    ("v2:overview", "/api/v2/overview", True),
    ("v2:charts/messages", "/api/v2/charts/messages?days=7", True),
    ("v2:charts/tools", "/api/v2/charts/tools?days=7", True),
    ("v2:top/groups", "/api/v2/top/groups?days=7&limit=5", True),
    ("v2:tools/catalog", "/api/v2/tools/catalog", True),
    ("v2:tools/stats", "/api/v2/tools/stats?days=7", True),
    ("v2:groups", "/api/v2/groups", True),
    ("v2:triggers", "/api/v2/triggers", True),
    ("v2:persona", "/api/v2/persona?scope=group_default", True),
    ("v2:scheduled", "/api/v2/scheduled?limit=5", True),
    ("v2:members/all", "/api/v2/members/all?limit=5", True),
    ("v2:browse/tables", "/api/v2/browse/tables", True),
    ("v2:novels", "/api/v2/novels", False),
    ("v2:config/toml", "/api/v2/config/toml", True),
    ("v2:memory/tree", "/api/v2/memory/tree", True),
    ("v2:models", "/api/v2/models", True),
    ("v2:group/capability", "/api/v2/group/capability?id=20001", True),
    ("v2:backup/list", "/api/v2/backup/list", True),
    # sessions/tokens 需要 is_admin 会话；只读 token 调用自检时降级为 warn，不算失败
    ("v2:sessions", "/api/v2/sessions", False),
    ("v2:tokens", "/api/v2/tokens", False),
    ("v2:domain?path=/health", "/api/v2/domain?path=/health", True),
    ("v2:domain?path=/stats", "/api/v2/domain?path=/stats", True),
    ("v2:ops/logs", "/api/v2/ops/logs?tail=5", False),
    ("v2:ops/metrics", "/api/v2/ops/metrics", False),
    ("v2:ops/cron", "/api/v2/ops/cron", False),
    ("v2:ops/images", "/api/v2/ops/images", False),
    ("domain:library", "/api/domain/library?limit=2", True),
    ("domain:contests", "/api/domain/contests?limit=2", True),
    ("domain:scores", "/api/domain/scores?limit=2", True),
    ("domain:stats", "/api/domain/stats", True),
    ("domain:groups", "/api/domain/groups", True),
    ("domain:archive", "/api/domain/archive", True),
    ("domain:recent-messages", "/api/domain/recent-messages?limit=2", False),
    ("v2:domain?path=/contests/list", "/api/v2/domain?path=/contests/list", True),
    ("v2:domain?path=/library/list", "/api/v2/domain?path=/library/list&limit=2", True),
    ("v2:domain?path=/typing/summary", "/api/v2/domain?path=/typing/summary&days=7", True),
    ("v2:domain?path=/reports/daily", "/api/v2/domain?path=/reports/daily", True),
    ("v2:domain?path=/version", "/api/v2/domain?path=/version", True),
    ("v2:domain?path=/contest/chart-data", "/api/v2/domain?path=/contest/chart-data&contest=HB&days=7", False),
    ("v2:domain?path=/novel/stats", "/api/v2/domain?path=/novel/stats", True),
    # ── v4 新增接口（分析 / 内容管理 / 运维 v2 / 健康历史）────────────
    ("v4:analytics/messages", "/api/v2/analytics/messages?days=7", True),
    ("v4:analytics/groups", "/api/v2/analytics/groups?days=7&limit=5", True),
    ("v4:analytics/senders", "/api/v2/analytics/senders?days=7&limit=5", True),
    ("v4:analytics/latency", "/api/v2/analytics/latency?days=7", True),
    ("v4:analytics/tokens", "/api/v2/analytics/tokens?days=7", True),
    ("v4:library", "/api/v2/library?limit=2", True),
    ("v4:contests", "/api/v2/contests", True),
    ("v4:members/leaderboard", "/api/v2/members/leaderboard?days=7&limit=3", True),
    ("v4:novels(cached+q)", "/api/v2/novels?limit=2", False),
    ("v4:ops/stats", "/api/v2/ops/stats", False),
    ("v4:ops/cron", "/api/v2/ops/cron", False),
    ("v4:health/history", "/api/v2/health/history?days=7", False),
    ("v4:cache/stats", "/api/v2/cache/stats", False),
    # ── v4.1 QQ 登录面板（snowluma 状态 / 扫码截图）──
    ("v4:qq/status", "/api/v2/qq/status", False),
    ("v4:qq/screen", "/api/v2/qq/screen", False),
    # ── v4.2 回复前缀开关（/runtime/reply-prefix.txt）──
    ("v4:prefix", "/api/v2/prefix", True),
]

# 写接口清单（自检不自动执行，避免副作用；这里登记给「自检」页做验收清单）
SELFTEST_WRITE_ENDPOINTS: list[dict] = [
    # QA P0-1：这两个写接口曾经漏 require_admin（只读令牌可发消息/改拟人配置）；
    # 现已由 _handle_api_v2 的统一 POST 闸门 + selftest 断言（security:readonly-write-403）保护。
    {"method": "POST", "path": "/api/v2/actions/run", "note": "执行动作（send_message 等，需管理员；只读令牌必须 403）"},
    {"method": "POST", "path": "/api/v2/humanlike", "note": "保存拟人模式 scopes（需管理员；只读令牌必须 403）"},
    {"method": "POST", "path": "/api/v2/config/toml", "note": "保存配置（备份+tomllib+sha 校验+审计）"},
    {"method": "POST", "path": "/api/v2/memory/file", "note": "写记忆/人设文件（白名单+备份+sha 校验+审计）"},
    {"method": "POST", "path": "/api/v2/models/switch", "note": "切换模型（RPC probe 热切换；改 effort 走文件+重启）"},
    {"method": "POST", "path": "/api/v2/group/capability", "note": "改群能力（代理 domain POST + 回读校验+审计）"},
    {"method": "POST", "path": "/api/v2/ops/rollback", "note": "真实安全回滚（需 confirm:true；宿主机代理 stop→rename→run→健康检查→失败自动恢复）"},
    {"method": "POST", "path": "/api/v2/ops/config-backup", "note": "备份 /runtime/config.toml 到 /opt/fm-admin/data/backups（宿主机代理执行）"},
    {"method": "POST", "path": "/api/v2/ops/cron-set", "note": "cron 写入未实现（固定返回 501）；只读用 GET /api/v2/ops/cron"},
    {"method": "DELETE", "path": "/api/v2/sessions/{id}", "note": "踢掉一个后台登录会话（脱敏 id 也可；默认不许踢自己，?self=1 放开）"},
    {"method": "GET", "path": "/api/v2/export/chat", "note": "下载聊天 CSV（流式+审计）"},
    {"method": "GET", "path": "/api/v2/export/audit", "note": "下载审计 CSV（流式+审计）"},
    {"method": "POST", "path": "/api/v2/backup/create", "note": "创建 bot/domain 备份（校验+审计）"},
    {"method": "POST", "path": "/api/v2/tokens/revoke", "note": "撤销 token（踢会话+审计）"},
    {"method": "GET", "path": "/api/v2/logs/stream", "note": "SSE 实时日志流"},
    {"method": "POST", "path": "/api/v2/qq/refresh", "note": "重新抓取 snowluma 桌面/二维码（需管理员）"},
    {"method": "POST", "path": "/api/v2/qq/restart", "note": "重启 snowluma|bot（需管理员；snowluma 真重启需 confirm=true，否则 409）"},
    {"method": "POST", "path": "/api/v2/prefix", "note": "回复前缀 set|off|reset（写 /runtime/reply-prefix.txt；需重启 bot 生效）"},
    {"method": "POST", "path": "/api/v2/prefix/apply", "note": "重启 fm-cosmobot 让前缀生效（管理员；可 dry_run=true 预览）"},
]

# selftest 安全断言用：只读会话对下列写接口必须 403（不产生副作用）。
# 单列出来是为了断言稳定：路径固定、不含占位符、只读会话在 require_admin 第一道就被拦。
SELFTEST_READONLY_DENY_PROBES: list[tuple[str, str, str]] = [
    ("POST", "/api/v2/actions/run", '{"name":"selftest-readonly-probe"}'),
    ("POST", "/api/v2/humanlike", '{"scopes":[]}'),
    ("POST", "/api/v2/config/toml", '{"content":"selftest-readonly-probe"}'),
    ("POST", "/api/v2/memory/file", '{"path":"selftest/readonly.md","content":"x"}'),
    ("POST", "/api/v2/models/switch", '{"provider":"deepseek-flash"}'),
    ("POST", "/api/v2/group/capability", '{"group_id":"0","feature":"x","enabled":false}'),
    ("POST", "/api/v2/ops/rollback", '{"image":"fm-cosmobot:runtime-selftest","confirm":true}'),
    ("POST", "/api/v2/ops/config-backup", "{}"),
    ("POST", "/api/v2/ops/cron-set", '{"line":"* * * * * true"}'),
    ("POST", "/api/v2/backup/create", '{"db":"bot"}'),
    ("POST", "/api/v2/tokens/revoke", '{"id":"selftest"}'),
    ("POST", "/api/v2/scheduled/cancel", '{"id":0}'),
    ("POST", "/api/v2/triggers/set", '{"group_id":"0","modes":[]}'),
    ("POST", "/api/v2/persona", '{"scope":"group_default","text":"x"}'),
    ("POST", "/api/v2/deploy/act", '{"action":"list","target":"bot"}'),
    ("DELETE", "/api/v2/sessions/selftest-probe", "{}"),
    ("POST", "/api/v2/qq/restart", '{"target":"bot","dry_run":true}'),
    ("POST", "/api/v2/prefix", '{"action":"off"}'),
    ("POST", "/api/v2/prefix/apply", '{"dry_run":true}'),
]


class _BodyTooLarge(Exception):
    pass


class Api(BaseHTTPRequestHandler):
    _response_started = False

    def send_response(self, code, message=None):  # noqa: D102 - 标记响应已开始，顶层兜底据此决定能否再发 JSON
        self._response_started = True
        super().send_response(code, message)
    server_version = "FMControl/0.1"
    protocol_version = "HTTP/1.1"
    timeout = 30

    def setup(self) -> None:
        super().setup()
        try:
            import socket as _socket
            self.connection.setsockopt(_socket.IPPROTO_TCP, _socket.TCP_NODELAY, 1)
        except OSError:
            pass

    def log_message(self, _format: str, *_args: object) -> None:
        return

    def authorized(self) -> bool:
        return session_from_request(self) is not None

    def current_session(self) -> dict | None:
        return session_from_request(self)

    def require_auth(self, api: bool = True) -> bool:
        if self.authorized():
            return True
        if api:
            self.send_error_json(HTTPStatus.UNAUTHORIZED, "未登录或登录已过期，请先登录。")
        else:
            self.send_response(HTTPStatus.FOUND)
            self.send_header("Location", "/login")
            self.send_header("Content-Length", "0")
            self.end_headers()
        return False

    def require_admin(self) -> bool:
        if not self.require_auth():
            return False
        session = self.current_session()
        if not session or not session.get("is_admin"):
            self.send_error_json(HTTPStatus.FORBIDDEN, "只读用户无权执行修改操作。")
            return False
        return True

    # ══ v4：限流闸门 ═════════════════════════════════════════════════
    def v2_rate_gate(self) -> bool:
        """每个 /api/v2 请求过令牌桶；超限返回 429（带 Retry-After）。

        自检内部探针（X-FM-Selftest: 1）不计数，否则 40+ 项自检会把自己的限流打爆。
        """
        if str(self.headers.get("X-FM-Selftest") or "") == "1":
            return True
        session = self.current_session()
        key = rate_limit_key_for(session, self)
        allowed, retry_after, remaining = rate_limit_check(key)
        if allowed:
            return True
        payload = json.dumps({
            "ok": False,
            "error": "请求过于频繁：每个会话平均 %d 次/分钟（突发 %d），请 %d 秒后重试。"
                     % (RATE_LIMIT_PER_MIN, RATE_LIMIT_BURST, retry_after),
            "retry_after": retry_after,
            "rate_limit": {"per_min": RATE_LIMIT_PER_MIN, "burst": RATE_LIMIT_BURST},
        }, ensure_ascii=False).encode("utf-8")
        self.send_response(HTTPStatus.TOO_MANY_REQUESTS)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Retry-After", str(retry_after))
        self.send_header("X-RateLimit-Limit", str(RATE_LIMIT_PER_MIN))
        self.send_header("X-RateLimit-Burst", str(RATE_LIMIT_BURST))
        self.send_header("X-RateLimit-Remaining", str(remaining))
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        try:
            self.wfile.write(payload)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        return False

    def handle_login(self) -> None:
        ip = client_ip(self)
        if login_locked(ip):
            self.send_error_json(HTTPStatus.TOO_MANY_REQUESTS, "登录失败次数过多，请 1 分钟后重试。")
            return
        payload = self.read_json()
        if not isinstance(payload, dict):
            login_failed(ip)
            self.send_error_json(HTTPStatus.BAD_REQUEST, "登录请求格式不正确。")
            return
        auth = read_auth()
        login_type = str(payload.get("type", "admin"))
        username = str(payload.get("username", ""))
        is_admin = False
        token_id = None
        valid = False
        if login_type == "admin":
            password = str(payload.get("password", ""))
            valid = secrets.compare_digest(username, str(auth.get("admin_username", "admin"))) and secrets.compare_digest(
                password_hash(str(auth.get("salt", "")), password), str(auth.get("admin_password_hash", ""))
            )
            is_admin = valid
        elif login_type == "token":
            supplied = str(payload.get("token", ""))
            for token in auth.get("tokens", []):
                expires = token.get("expires_at")
                expired = bool(expires and float(expires) <= time.time())
                if token.get("enabled", True) and not expired and secrets.compare_digest(supplied, str(token.get("value", ""))):
                    valid = True
                    username = str(token.get("name") or "token-user")
                    token_id = token.get("id")
                    # v3: token 记录可选 is_admin（默认 false，保持既有 token 只读语义）。
                    # 只有 admin 会话创建 token 时才能显式指定；用于夜间自动化写操作。
                    is_admin = bool(token.get("is_admin", False))
                    token["last_used_at"] = time.time()
                    try:
                        write_auth(auth)
                    except Exception:
                        pass
                    break
        else:
            self.send_error_json(HTTPStatus.BAD_REQUEST, "不支持的登录方式。")
            return
        if not valid:
            login_failed(ip)
            self.send_error_json(HTTPStatus.UNAUTHORIZED, "用户名、密码或 Token 不正确。")
            return
        clear_login_failures(ip)
        session_id = secrets.token_hex(16)
        with LOCK:
            SESSIONS[session_id] = {"username": username, "login_time": time.time(), "is_admin": is_admin, "token_id": token_id}
            _save_sessions()
        self.send_response(HTTPStatus.OK)
        self.send_header("Set-Cookie", f"fm_session={session_id}; Path=/; HttpOnly; SameSite=Lax; Max-Age={SESSION_TTL}")
        self.send_header("Content-Type", "application/json; charset=utf-8")
        body = json.dumps({"ok": True, "username": username, "is_admin": is_admin}, ensure_ascii=False).encode("utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def handle_token_list(self) -> None:
        session = self.current_session()
        if not session or not session.get("is_admin"):
            self.send_error_json(HTTPStatus.FORBIDDEN, "只有管理员可以管理 Token。")
            return
        self.send_json(HTTPStatus.OK, {"ok": True, "items": [masked_token(item) for item in read_auth().get("tokens", [])]})

    def handle_token_create(self) -> None:
        session = self.current_session()
        if not session or not session.get("is_admin"):
            self.send_error_json(HTTPStatus.FORBIDDEN, "只有管理员可以管理 Token。")
            return
        payload = self.read_json()
        name = str(payload.get("name", "")).strip() if isinstance(payload, dict) else ""
        if not name:
            self.send_error_json(HTTPStatus.BAD_REQUEST, "Token 名称不能为空。")
            return
        expires_at = payload.get("expires_at") if isinstance(payload, dict) else None
        if expires_at:
            try:
                expires_at = float(expires_at)
                if expires_at <= time.time():
                    raise ValueError
            except (TypeError, ValueError):
                self.send_error_json(HTTPStatus.BAD_REQUEST, "过期时间必须是未来时间戳。")
                return
        token = secrets.token_hex(16)
        is_admin = False
        if isinstance(payload, dict):
            is_admin = bool(payload.get("is_admin", False))
        item = {"id": secrets.token_hex(16), "value": token, "name": name[:120],
                "created_at": time.time(), "created_by": session["username"],
                "expires_at": expires_at, "enabled": True, "is_admin": is_admin}
        auth = read_auth()
        auth.setdefault("tokens", []).append(item)
        write_auth(auth)
        record_audit("create", "tokens", item["id"], session["username"])
        self.send_json(HTTPStatus.OK, {"ok": True, "token": token, "item": masked_token(item)})

    def handle_token_revoke(self, token_id: str) -> None:
        session = self.current_session()
        if not session or not session.get("is_admin"):
            self.send_error_json(HTTPStatus.FORBIDDEN, "只有管理员可以管理 Token。")
            return
        auth = read_auth()
        item = next((x for x in auth.get("tokens", []) if str(x.get("id")) == token_id), None)
        if item is None:
            self.send_error_json(HTTPStatus.NOT_FOUND, "Token 不存在。")
            return
        item["enabled"] = False
        item["revoked_at"] = time.time()
        write_auth(auth)
        record_audit("revoke", "tokens", token_id, session["username"])
        self.send_json(HTTPStatus.OK, {"ok": True})

    def handle_password_change(self) -> None:
        session = self.current_session()
        payload = self.read_json()
        old_password = str(payload.get("old_password", "")) if isinstance(payload, dict) else ""
        new_password = str(payload.get("new_password", "")) if isinstance(payload, dict) else ""
        confirm_password = str(payload.get("confirm_password", "")) if isinstance(payload, dict) else ""
        auth = read_auth()
        if not session or not session.get("is_admin"):
            self.send_error_json(HTTPStatus.FORBIDDEN, "只有管理员可以修改密码。")
            return
        if not secrets.compare_digest(password_hash(str(auth.get("salt", "")), old_password), str(auth.get("admin_password_hash", ""))):
            self.send_error_json(HTTPStatus.UNAUTHORIZED, "旧密码不正确。")
            return
        if len(new_password) < 8:
            self.send_error_json(HTTPStatus.BAD_REQUEST, "新密码至少需要 8 位。")
            return
        if new_password != confirm_password:
            self.send_error_json(HTTPStatus.BAD_REQUEST, "两次输入的新密码不一致。")
            return
        salt = secrets.token_hex(16)
        auth["salt"] = salt
        auth["admin_password_hash"] = password_hash(salt, new_password)
        write_auth(auth)
        record_audit("change_password", "auth", session["username"], session["username"])
        self.send_json(HTTPStatus.OK, {"ok": True})

    def _maybe_gzip(self, body: bytes, content_type: str) -> tuple[bytes, str]:
        if len(body) >= 1024 and "gzip" in str(self.headers.get("Accept-Encoding") or "").lower() and (
            content_type.startswith(("application/json", "text/", "application/javascript", "image/svg"))
        ):
            return gzip.compress(body, 6), "gzip"
        return body, ""

    def send_json(self, status: int, payload: object) -> None:
        encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        encoded, encoding = self._maybe_gzip(encoded, "application/json")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        if encoding:
            self.send_header("Content-Encoding", encoding)
            self.send_header("Vary", "Accept-Encoding")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def send_bytes(self, status: int, payload: bytes, content_type: str) -> None:
        payload, encoding = self._maybe_gzip(payload, content_type)
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        if encoding:
            self.send_header("Content-Encoding", encoding)
            self.send_header("Vary", "Accept-Encoding")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def send_error_json(self, status: int, message: str) -> None:
        self.send_json(status, {"ok": False, "error": message})

    # 请求体上限：默认 2MB；带图发送（actions/run 的 image_base64）单独放宽到 14MB。
    READ_JSON_MAX_BYTES = 2 * 1024 * 1024
    READ_JSON_IMAGE_MAX_BYTES = 14 * 1024 * 1024

    def read_json(self, max_bytes: int | None = None) -> object:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            return None
        limit = max_bytes or self.READ_JSON_MAX_BYTES
        if length < 0:
            self.close_connection = True
            return None
        if length > limit:
            # 超限拒绝：64MB 内把 body 排空再回 413（不进内存），
            # 免得客户端还在发送就被断连接、连错误 JSON 都收不到；更大的直接关。
            if length <= 64 * 1024 * 1024:
                remaining = length
                while remaining > 0:
                    chunk = self.rfile.read(min(65536, remaining))
                    if not chunk:
                        break
                    remaining -= len(chunk)
            else:
                self.close_connection = True
            raise _BodyTooLarge(f"请求体过大（上限 {limit // (1024 * 1024)}MB）")
        try:
            return json.loads(self.rfile.read(length).decode("utf-8"))
        except (ValueError, json.JSONDecodeError, UnicodeDecodeError):
            return None

    def handle_rpc_proxy(self) -> None:
        """转发白名单内的 RPC 方法给机器人，供管理面板使用。"""
        payload = self.read_json()
        if not isinstance(payload, dict):
            self.send_error_json(HTTPStatus.BAD_REQUEST, "请求体必须是 JSON 对象。")
            return
        method = str(payload.get("method", "")).strip()
        params = payload.get("params")
        if not method:
            self.send_error_json(HTTPStatus.BAD_REQUEST, "缺少 method。")
            return
        if not isinstance(params, dict):
            params = {}
        if not rpc_method_allowed(method):
            record_audit("rpc-blocked", "rpc", method, "admin")
            self.send_error_json(HTTPStatus.FORBIDDEN, "方法未在允许列表中：" + method)
            return
        # P3-a: 配置类方法还要看动作。config.model / config.image_model 的
        # add / edit 需要传 base_url + api_key，属于改基础设施，不放行。
        if not rpc_action_allowed(method, params):
            action = str(params.get("action") or "")
            record_audit("rpc-blocked", "rpc", f"{method}:{action}", "admin")
            self.send_error_json(
                HTTPStatus.FORBIDDEN,
                f"该动作未被允许：{method} action={action or '(空)'}",
            )
            return
        result = fetch_rpc(method, params)
        record_audit("rpc", "rpc", method, "admin")
        self.send_json(HTTPStatus.OK if result.get("ok") else HTTPStatus.BAD_GATEWAY, result)

    def _do_GET(self) -> None:
        request = urlparse(self.path)
        if request.path in ("/login", "/login.html"):
            # QA P2-2：/login.html 直接访问以前会落到 require_auth 返回 401 JSON；
            # 登录页本身必须免鉴权（书签/外部文档会直接指向它）。
            self.send_static("login.html")
            return
        if request.path == "/" and not self.authorized():
            self.require_auth(api=False)
            return
        if request.path.startswith("/static/"):
            self.send_static(request.path.removeprefix("/static/"))
            return
        if request.path == "/api/health":
            try:
                _sdir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
                asset_ver = str(max((int(os.path.getmtime(os.path.join(_sdir, f))) for f in os.listdir(_sdir) if os.path.isfile(os.path.join(_sdir, f))), default=0))
            except Exception:
                asset_ver = "0"
            try:
                import api_v2 as _v2_health
                _presence = _v2_health.bot_presence()
            except Exception:
                _presence = {}
            _model = str(_presence.get("model") or "")
            self.send_json(HTTPStatus.OK, {"ok": True, "service": "fm-control-center", "auth_required": True, "asset_ver": asset_ver,
                                           "bot_online": bool(_presence.get("bot_online")),
                                           "fmbot_online": bool(_presence.get("fmbot_online")),
                                           "bridge_online": bool(_presence.get("bridge_online")),
                                           "fmbot_error": str(_presence.get("fmbot_error") or ""),
                                           "bridge_error": str(_presence.get("bridge_error") or ""),
                                           "active_model": _model,
                                           "primary_provider": "agy" if _presence.get("bridge_online") else "",
                                           "reasoning_effort": _model.rsplit("-", 1)[-1] if _model.endswith(("-low", "-medium", "-high")) else ""})
        elif request.path == "/api/auth/me":
            session = self.current_session()
            if not session:
                self.send_error_json(HTTPStatus.UNAUTHORIZED, "未登录或登录已过期，请先登录。")
            else:
                self.send_json(HTTPStatus.OK, {"ok": True, "username": session["username"], "is_admin": bool(session.get("is_admin"))})
        elif request.path == "/api/internal/quota_summary":
            client_ip = str((self.client_address or ("", 0))[0] or "")
            if not (client_ip in {"127.0.0.1", "::1"} or client_ip.startswith("172.")):
                self.send_error_json(HTTPStatus.FORBIDDEN, "仅允许本机或内网访问")
                return
            self.send_json(HTTPStatus.OK, {"ok": True, "summary_text": _format_quota_summary_text()})
        elif request.path == "/api/auth/tokens":
            self.handle_token_list()
        elif request.path == "/console":
            if not self.require_auth(api=False):
                return
            self.send_static("index.html")
        elif request.path in {"/now", "/classic"}:
            # 旧入口已退役（now.html/经典版无引用）：书签跳回新版首页，不再发旧页面。
            self.send_response(HTTPStatus.FOUND)
            self.send_header("Location", "/")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        elif not self.require_auth():
            return
        elif request.path.startswith("/api/v2/"):
            self.handle_api_v2(request)
        elif request.path == "/api/search":
            keyword = parse_qs(request.query).get("q", [""])[0]
            self.send_json(HTTPStatus.OK, {"ok": True, "data": global_search(keyword)})
        elif request.path == "/api/overview":
            # 四个外呼并行；/stats 只取一次复用（以前串行且重复调两次）。
            with ThreadPoolExecutor(max_workers=4) as _pool:
                _f_health = _pool.submit(fetch_domain, "/health")
                _f_stats = _pool.submit(fetch_domain, "/stats")
                _f_archive = _pool.submit(fetch_domain, "/archive/status")
                _f_rpc = _pool.submit(fetch_rpc, "config.snapshot")
                _health, _stats = _f_health.result(), _f_stats.result()
                _archive, _rpc_snap = _f_archive.result(), _f_rpc.result()
            self.send_json(HTTPStatus.OK, {
                "ok": True,
                "generated_at": time.time(),
                "domain": _health,
                "stats": _stats,
                "archive": _archive,
                "state": config_state_from_snapshot(_rpc_snap, _stats),
            })
        elif request.path == "/api/observability/overview":
            self.send_json(HTTPStatus.OK, observability_overview(parse_qs(request.query)))
        elif request.path == "/api/health/score":
            self.send_json(HTTPStatus.OK, health_score())
        elif request.path == "/api/errors/stats":
            self.send_json(HTTPStatus.OK, error_stats())
        elif request.path == "/api/logs/stream":
            self.send_json(HTTPStatus.OK, log_stream())
        elif request.path == "/api/models/stats":
            self.send_json(HTTPStatus.OK, model_stats())
        elif request.path == "/api/dashboard/advanced":
            domain_result = fetch_domain("/stats/advanced")
            audit_result = fetch_rpc("audit.recent", {"limit": 500})
            self.send_json(HTTPStatus.OK, {"ok": True, "domain": domain_result, "audit": audit_result})
        elif request.path.startswith("/api/domain/scores/user/fm/"):
            username = unquote(request.path.removeprefix("/api/domain/scores/user/fm/").strip("/"))
            try:
                days = min(max(int(parse_qs(request.query).get("days", ["30"])[0]), 1), 365)
            except ValueError:
                days = 30
            self.send_json(HTTPStatus.OK, score_user_fm_detail(username, days))
        elif request.path == "/api/domain/user/score-sources":
            username = parse_qs(request.query).get("username", [""])[0].strip()
            self.send_json(HTTPStatus.OK, score_user_sources(username))
        elif request.path.startswith("/api/domain/scores/user/"):
            username = unquote(request.path.removeprefix("/api/domain/scores/user/").strip("/"))
            self.send_json(HTTPStatus.OK, score_user_detail(username))
        elif request.path == "/api/logs":
            items = filtered_audit(parse_qs(request.query))
            self.send_json(HTTPStatus.OK, {"ok": True, "items": items, "total": len(items)})
        elif request.path.startswith("/api/domain/"):
            name = request.path.removeprefix("/api/domain/")
            if name.startswith("reports/"):
                result = fetch_domain_binary("/reports/" + name.removeprefix("reports/"), request.query)
                if result is None:
                    self.send_error_json(HTTPStatus.SERVICE_UNAVAILABLE, "数据服务暂时不可用：报表接口无法访问。")
                else:
                    self.send_bytes(HTTPStatus.OK, result[0], result[1] or "image/png")
            elif name in ("recent-messages", "messages"):
                # domain 没有 /recent_messages 路由（历史 404）：最近消息直接查 bot sqlite 的 chat_log。
                import api_v2 as v2module
                query = parse_qs(request.query)
                data = v2module.message_search(
                    (query.get("q") or [""])[0],
                    (query.get("chat") or query.get("group_id") or [""])[0],
                    _int_arg((query.get("days") or ["0"])[0], 0),
                    _int_arg((query.get("limit") or ["50"])[0], 50),
                )
                self.send_json(HTTPStatus.OK, {
                    "ok": True,
                    "data": data["rows"],
                    "items": data["rows"],
                    "total": data["count"],
                })
            else:
                path = DOMAIN_READS.get(name, "/" + name)
                query_text = request.query or ""
                # 旧的 limit=50 默认值从 path 挪到这里：用户传了 limit 就用用户的，不拼第二个 "?"。
                if name in ("library", "contests", "scores") and "limit=" not in query_text:
                    query_text = (query_text + "&" if query_text else "") + "limit=50"
                result = fetch_domain(path, query_text)
                if isinstance(result.get("data"), list):
                    result["items"] = result["data"]
                    result["total"] = int(result.get("total", len(result["data"])))
                self.send_json(HTTPStatus.OK if result["ok"] else HTTPStatus.SERVICE_UNAVAILABLE, result)
        elif request.path == "/api/runtime/audit":
            result = fetch_rpc("audit.recent", {"limit": 50})
            if isinstance(result.get("data"), list):
                result["items"] = result["data"]
                result["total"] = int(result.get("total", len(result["data"])))
            self.send_json(HTTPStatus.OK if result["ok"] else HTTPStatus.BAD_GATEWAY, result)
        elif request.path == "/api/runtime/media":
            result = fetch_rpc("media.stats", {"limit": 20})
            self.send_json(HTTPStatus.OK if result["ok"] else HTTPStatus.BAD_GATEWAY, result)
        elif request.path == "/api/runtime/concurrency":
            result = fetch_rpc("concurrency.list")
            self.send_json(HTTPStatus.OK if result["ok"] else HTTPStatus.BAD_GATEWAY, result)
        elif request.path == "/api/runtime/config":
            result = fetch_rpc("config.snapshot")
            self.send_json(HTTPStatus.OK if result["ok"] else HTTPStatus.BAD_GATEWAY, result)
        elif request.path == "/api/runtime/config/models":
            result = fetch_rpc("config.model", {"action": "status"})
            self.send_json(HTTPStatus.OK if result["ok"] else HTTPStatus.BAD_GATEWAY, {"ok": True, "items": (result.get("data") or {}).get("models", [])} if result["ok"] else result)
        elif request.path == "/api/runtime/config/image_models":
            result = fetch_rpc("config.image_model", {"action": "status"})
            self.send_json(HTTPStatus.OK if result["ok"] else HTTPStatus.BAD_GATEWAY, {"ok": True, "items": (result.get("data") or {}).get("models", [])} if result["ok"] else result)
        elif request.path == "/api/runtime/config/versions":
            self.send_json(HTTPStatus.OK, {"ok": True, "items": list(reversed(read_state()["config_versions"]))})
        elif request.path.startswith("/api/runtime/config/versions/") and request.path.endswith("/diff"):
            version_id = request.path.removeprefix("/api/runtime/config/versions/").removesuffix("/diff").strip("/")
            version = next((item for item in read_state()["config_versions"] if item["id"] == version_id), None)
            if version is None:
                self.send_error_json(HTTPStatus.NOT_FOUND, "配置版本不存在。")
            else:
                self.send_json(HTTPStatus.OK, {"ok": True, "version_id": version_id, "changes": version.get("changes", [])})
        elif request.path.startswith("/api/runtime/config/versions/"):
            version_id = request.path.removeprefix("/api/runtime/config/versions/").strip("/")
            version = next((item for item in read_state()["config_versions"] if item["id"] == version_id), None)
            if version is None:
                self.send_error_json(HTTPStatus.NOT_FOUND, "配置版本不存在。")
            else:
                self.send_json(HTTPStatus.OK, {"ok": True, "version": version})
        elif request.path.startswith("/api/collections/"):
            self.collection_get(request.path.removeprefix("/api/collections/"), parse_qs(request.query))
        elif request.path == "/":
            # 统一从 index.html 返回最新前端入口，避免与旧 console.html hash 脱节白屏
            self.send_static("index.html")
        elif request.path.startswith("/static/"):
            self.send_static(request.path.removeprefix("/static/"))
        elif request.path == "/favicon.ico":
            self.send_error_json(HTTPStatus.NOT_FOUND, "资源不存在。")
        else:
            self.send_error_json(HTTPStatus.NOT_FOUND, "接口不存在。")

    def collection_get(self, raw_path: str, _query: dict) -> None:
        parts = [part for part in raw_path.split("/") if part]
        if not parts or parts[0] not in COLLECTIONS or len(parts) > 2:
            self.send_error_json(HTTPStatus.NOT_FOUND, "管理资源不存在。")
            return
        items = read_state()[parts[0]]
        if len(parts) == 1:
            self.send_json(HTTPStatus.OK, {"ok": True, "items": list(items.values())})
        else:
            item = items.get(parts[1])
            if item is None:
                self.send_error_json(HTTPStatus.NOT_FOUND, "记录不存在。")
            else:
                self.send_json(HTTPStatus.OK, {"ok": True, "item": item})


    def handle_api_v2(self, request) -> None:
        """v4 包装层：限流闸门 + 慢接口日志（>2s 记 error），业务在 _handle_api_v2。"""
        started = time.monotonic()
        if not self.v2_rate_gate():
            return
        try:
            self._handle_api_v2(request)
        finally:
            elapsed_ms = (time.monotonic() - started) * 1000.0
            path = str(getattr(request, "path", "") or "")
            if elapsed_ms >= SLOW_REQUEST_MS and not any(token in path for token in SLOW_PATH_SKIP):
                try:
                    record_error("slow", "慢接口 %.0fms（阈值 %.0fms）：%s"
                                 % (elapsed_ms, SLOW_REQUEST_MS, path), "admin", path)
                except Exception:  # noqa: BLE001
                    pass

    def _handle_api_v2(self, request) -> None:
        """一次性补齐的后台 v2 接口（见 api_v2.py）。"""
        import api_v2 as v2
        import api_v4 as v4
        import api_v5 as v5
        query = parse_qs(request.query)
        arg = lambda name, default="": (query.get(name, [default])[0] or default)
        route = request.path[len("/api/v2/"):].strip("/")

        # 2026-11-15 QA P0 修复：v2 的所有写操作必须管理员会话。
        # 之前 actions/run、humanlike 等分支漏了 require_admin，只读 token 可发消息/改拟人配置。
        if self.command == "POST" and not self.require_admin():
            return
        actor = (self.headers.get("X-FM-Admin-Actor") or "admin").strip()[:80] or "admin"

        def method_not_allowed(allow: str) -> None:
            self.send_error_json(HTTPStatus.METHOD_NOT_ALLOWED, "该接口只接受 " + allow + " 请求。")

        try:
            if route == "overview":
                data = v2.overview(fetch_domain, fetch_rpc)
            elif route == "charts/messages":
                data = v2.charts_messages(_int_arg(arg("days", "14"), 14), arg("chat"))
            elif route == "charts/tools":
                data = v2.charts_tools(_int_arg(arg("days", "14"), 14))
            elif route == "top/groups":
                data = v2.top_groups(_int_arg(arg("days", "30"), 30), _int_arg(arg("limit", "15"), 15), fetch_domain)
            elif route == "tools/catalog":
                data = v2.tools_catalog(_int_arg(arg("days", "0"), 0))
            elif route == "triggers":
                data = v2.triggers_get(arg("group_id"), fetch_rpc, lambda: read_state().get("triggers") or {})
            elif route == "triggers/set":
                if self.command != "POST":
                    method_not_allowed("POST")
                    return
                if not self.require_admin():
                    return
                payload = self.read_json()
                if not isinstance(payload, dict):
                    raise v2.ApiError("请求体必须是 JSON 对象")
                data = v2.triggers_set(
                    payload.get("group_id"),
                    payload.get("modes"),
                    payload.get("keywords"),
                    fetch_rpc,
                )
                record_audit("set", "triggers", str(payload.get("group_id") or ""), actor)
            elif route == "persona":
                if self.command == "POST":
                    if not self.require_admin():
                        return
                    payload = self.read_json()
                    if not isinstance(payload, dict):
                        raise v2.ApiError("请求体必须是 JSON 对象")
                    data = v2.persona_write(
                        payload.get("scope") or arg("scope"),
                        payload.get("id") or arg("id"),
                        payload.get("text"),
                        payload.get("action"),
                        fetch_rpc,
                    )
                    record_audit(str(data.get("action") or "set"), "persona", str(data.get("scope") or ""), actor)
                else:
                    data = v2.persona_read(arg("scope"), arg("id"), fetch_rpc, fetch_domain)
            elif route == "scheduled":
                data = v2.scheduled_list(
                    arg("limit", "50"), arg("offset", "0"), arg("chat"), arg("sender"), arg("q"),
                    arg("future").lower() in {"1", "true", "yes", "on"},
                )
                if isinstance(data, dict):
                    # 系统定时读宿主机真 crontab（ops 代理，缓存+后台刷新不阻塞本页），
                    # 不再写死清单——写死的和实际 cron 对不上只会误导。
                    try:
                        _cron = v4.ops_cron_list("0", "")
                    except Exception:
                        _cron = {}
                    _timers = []
                    for _e in (_cron.get("entries") or []):
                        if not isinstance(_e, dict) or _e.get("env"):
                            continue
                        _cmd = str(_e.get("command") or "").strip()
                        _name = _cron_timer_name(_cmd)
                        _timers.append({
                            "name": _name,
                            "cron": str(_e.get("schedule") or ""),
                            "note": (str(_e.get("source") or "crontab") + " · " + _cmd)[:220],
                        })
                    data["system_timers"] = _timers
                    data["system_timers_source"] = _cron.get("source") or "host-ops-agent:crontab"
                    data["system_timers_warming"] = bool(_cron.get("warming"))
            elif route == "scheduled/cancel":
                if self.command != "POST":
                    method_not_allowed("POST")
                    return
                if not self.require_admin():
                    return
                payload = self.read_json()
                if not isinstance(payload, dict):
                    raise v2.ApiError("请求体必须是 JSON 对象")
                data = v2.scheduled_cancel(payload.get("id"))
                record_audit("cancel", "scheduled", str(data.get("id") or ""), actor)
            elif route == "members/profile":
                # QA P2-1：前端 fallback 用 ?user_id= 会拿到 400“缺少成员 id”；
                # 这里同时接受 id / user_id / qq / sender_id 四种写法。
                data = v2.member_profile(
                    arg("id") or arg("user_id") or arg("qq") or arg("sender_id"),
                    fetch_domain,
                )
            elif route == "deploy/status":
                data = v2.deploy_status(
                    arg("request_id"),
                    arg("force").lower() in {"1", "true", "yes", "on"},
                )
            elif route == "deploy/act":
                if self.command != "POST":
                    method_not_allowed("POST")
                    return
                if not self.require_admin():
                    return
                payload = self.read_json()
                if not isinstance(payload, dict):
                    raise v2.ApiError("请求体必须是 JSON 对象")
                data = v2.deploy_act(payload.get("action"), payload.get("target") or "bot")
                record_audit("deploy", "ops", f"{payload.get('action')}:{payload.get('target') or 'bot'}", actor)
            elif route.startswith("fmbot/"):
                sub = route.removeprefix("fmbot/")
                if sub == "overview":
                    if self.command != "GET":
                        method_not_allowed("GET")
                        return
                    with ThreadPoolExecutor(max_workers=6) as pool:
                        f_h = pool.submit(_fmbot_req, "GET", "/health", None, 4.0)
                        f_c = pool.submit(_fmbot_req, "GET", "/v1/config", None, 4.0)
                        f_s = pool.submit(_fmbot_req, "GET", "/v1/skills", None, 4.0)
                        f_g = pool.submit(_fmbot_req, "GET", "/v1/goals", None, 4.0)
                        f_a = pool.submit(_fmbot_req, "GET", "/v1/approvals", None, 4.0)
                        f_t = pool.submit(_fmbot_req, "GET", "/v1/traces?limit=100", None, 4.0)
                        f_hl = pool.submit(_fmbot_req, "GET", "/v1/humanlike", None, 4.0)
                        f_rf = pool.submit(_fmbot_req, "GET", "/v1/reflections", None, 4.0)
                        f_soc = pool.submit(_fmbot_req, "GET", "/v1/social?limit=50", None, 4.0)
                        _health = f_h.result()
                        _config = f_c.result()
                        try:
                            _canon = v2.canonical_model_state()
                        except Exception:
                            _canon = {}
                        if isinstance(_canon, dict) and _canon.get("model"):
                            for _d in (_health, _config):
                                if isinstance(_d, dict):
                                    _d["active_model"] = str(_canon["model"])
                                    _d["primary_provider"] = str(_canon.get("provider") or _d.get("primary_provider") or "")
                                    if _canon.get("effort"):
                                        _d["reasoning_effort"] = str(_canon["effort"])
                                    if _canon.get("provider") == "agy":
                                        _d["agy_model"] = str(_canon["model"])
                                    elif _canon.get("provider") == "codex":
                                        _d["codex_model"] = str(_canon["model"])
                                    elif _canon.get("provider") == "deepseek":
                                        _d["deepseek_model"] = str(_canon["model"])
                        data = {
                            "health": _health,
                            "config": _config,
                            "skills": (f_s.result().get("skills") or []),
                            "builtin_skills": (f_s.result().get("builtin_skills") or []),
                            "goals": (f_g.result().get("goals") or []),
                            "approvals": (f_a.result().get("approvals") or []),
                            "traces": (f_t.result().get("traces") or []),
                            "traces_total": (f_t.result().get("total") or 0),
                            "trace_stats": (f_t.result().get("stats") or {}),
                            "humanlike_scopes": (f_hl.result().get("scopes") or []),
                            "reflections": (f_rf.result().get("reflections") or []),
                            "social_events": (f_soc.result().get("events") or []),
                            "social_pending": (f_soc.result().get("pending") or 0),
                        }
                elif sub == "traces" and self.command == "GET":
                    _lim = max(1, min(200, _int_arg(arg("limit", "100"), 100)))
                    _off = max(0, _int_arg(arg("offset", "0"), 0))
                    data = _fmbot_req("GET", f"/v1/traces?limit={_lim}&offset={_off}", None, 6.0)
                elif sub == "social" and self.command == "GET":
                    _soc_q = {"limit": max(1, min(200, _int_arg(arg("limit", "100"), 100)))}
                    if arg("status"):
                        _soc_q["status"] = arg("status")
                    data = _fmbot_req("GET", "/v1/social?" + urlencode(_soc_q), None, 6.0)
                else:
                    if self.command != "POST":
                        method_not_allowed("POST")
                        return
                    if not self.require_admin():
                        return
                    payload = self.read_json() or {}
                    if not isinstance(payload, dict):
                        raise v2.ApiError("请求体必须是 JSON 对象")
                    if sub in ("skills/toggle", "goals/update", "goals/delete", "approvals/create",
                               "social/decide", "social/simulate", "sync/reconcile"):
                        _map = {"skills/toggle": "/v1/skills/toggle", "goals/update": "/v1/goals/update",
                                "goals/delete": "/v1/goals/delete", "approvals/create": "/v1/approvals/create",
                                "social/decide": "/v1/social/decide", "social/simulate": "/v1/social/simulate",
                                "sync/reconcile": "/v1/sync/reconcile"}
                        payload = {**payload, "actor": actor}
                        data = _fmbot_req("POST", _map[sub], payload, 30.0)
                        if isinstance(data, dict) and data.get("ok") is False:
                            raise v2.ApiError(str(data.get("error") or "fmbot 操作失败"), 502)
                        record_audit(sub.replace("/", "_"), "fmbot", str(payload.get("name") or payload.get("id") or payload.get("kind") or ""), actor)
                    elif sub == "ask":
                        data = _fmbot_req("POST", "/v1/ask", payload, 90.0)
                        record_audit("ask", "fmbot", str(payload.get("platform") or "qq"), actor)
                    elif sub == "goals":
                        data = _fmbot_req("POST", "/v1/goals", payload, 10.0)
                        record_audit("goal_add", "fmbot", str(payload.get("title") or "")[:40], actor)
                    elif sub == "goals/complete":
                        data = _fmbot_req("POST", "/v1/goals/complete", payload, 10.0)
                        record_audit("goal_complete", "fmbot", str(payload.get("id") or ""), actor)
                    elif sub == "heartbeat":
                        data = _fmbot_req("POST", "/v1/autonomy/tick", {"force": True}, 60.0)
                        record_audit("heartbeat", "fmbot", "manual", actor)
                    elif sub == "approvals":
                        data = _fmbot_req("POST", "/v1/approvals/decide", payload, 20.0)
                        record_audit("approval", "fmbot", f"{payload.get('id')}:{payload.get('approve')}", actor)
                    elif sub == "humanlike":
                        data = _fmbot_req("POST", "/v1/humanlike", payload, 10.0)
                        record_audit("humanlike", "fmbot", f"{payload.get('scope') or payload.get('chat_id')}:{payload.get('enabled')}", actor)
                    else:
                        raise v2.ApiError(f"未知 fmbot 子路由：{sub}")
            elif route == "humanlike":
                if self.command == "POST":
                    payload = self.read_json() or {}
                    scopes = payload.get("scopes") if isinstance(payload, dict) else []
                    data = v2.humanlike_set_scopes(scopes if isinstance(scopes, list) else [])
                else:
                    data = v2.humanlike_state()
            elif route == "members":
                data = v2.member_search(arg("q"))
            elif route == "messages":
                _msg_limit = max(1, min(200, _int_arg(arg("limit", "100"), 100)))
                _msg_offset = max(0, min(100000, _int_arg(arg("offset", "0"), 0)))
                _msg_images = arg("has_images").lower() in {"1", "true", "yes", "on"}
                if arg("recalls_only").lower() in {"1", "true", "yes", "on"}:
                    data = _enrich_message_rows(v5.decode_message_rows(_recalls_filtered(
                        arg("chat"), arg("sender"), arg("q"), arg("date_from"), arg("date_to"),
                        _msg_limit, _msg_offset)))
                elif arg("around_ts"):
                    _ctx_q = urlencode({
                        "chat": arg("chat"), "ts": arg("around_ts"),
                        "sender": arg("sender"), "prompt": arg("prompt")[:200],
                        "span": _int_arg(arg("span", "25"), 25),
                        "duration_ms": _int_arg(arg("duration_ms", "0"), 0),
                    })
                    data = _enrich_message_rows(v5.decode_message_rows(
                        _fmbot_req("GET", "/v1/admin/messages/context?" + _ctx_q, None, 6.0)))
                elif arg("around"):
                    data = _enrich_message_rows(v5.decode_message_rows(
                        _messages_context(arg("around"), _int_arg(arg("span", "25"), 25))))
                elif arg("triggered").lower() in {"1", "true", "yes", "on"}:
                    data = _merge_recalls(_enrich_message_rows(v5.decode_message_rows(_messages_triggered(
                        arg("q"), arg("chat"), arg("sender"), arg("date_from"), arg("date_to"),
                        arg("kind"), _msg_images, _msg_limit, _msg_offset))), arg("chat"))
                elif arg("sender") or arg("date_from") or arg("date_to") or arg("kind") in ("group", "private") or arg("at_fm").lower() in {"1", "true", "yes", "on"}:
                    data = _merge_recalls(_enrich_message_rows(v5.decode_message_rows(_messages_filtered(
                        arg("q"), arg("chat"), arg("sender"), arg("date_from"), arg("date_to"),
                        arg("kind"), _msg_images, _msg_limit, _msg_offset,
                        arg("at_fm").lower() in {"1", "true", "yes", "on"}))), arg("chat"))
                else:
                    data = _merge_recalls(_enrich_message_rows(v5.decode_message_rows(_merge_admin_sent(
                        v2.message_search(
                            arg("q"),
                            arg("chat"),
                            _int_arg(arg("days", "0"), 0),
                            _msg_limit,
                            _msg_offset,
                            _msg_images,
                            arg("bot").lower() in {"1", "true", "yes", "on"},
                        ),
                        arg("chat"), arg("q"), _msg_limit, _msg_offset, _msg_images,
                    ))), arg("chat"), inject=bool(arg("chat")) and _msg_offset == 0 and not arg("q"))
            elif route == "media":
                raw_bytes, mime = v2.media_file_read(arg("id"))
                self.send_bytes(HTTPStatus.OK, raw_bytes, mime)
                return
            elif route == "tools/audit":
                data = v2.tools_audit(max(1, min(90, _int_arg(arg("days", "7"), 7))), arg("tool"), arg("status"),
                                      max(1, min(500, _int_arg(arg("limit", "200"), 200))))
            elif route == "tools/stats":
                data = v2.tools_stats(_int_arg(arg("days", "7"), 7))
            elif route == "groups":
                # 外呼并行：groups_overview / OneBot 群 / OneBot 好友 /
                # 私聊统计 / registry 互不依赖，以前全串行。
                with ThreadPoolExecutor(max_workers=5) as _pool:
                    _f_raw = _pool.submit(v2.groups_overview, fetch_domain)
                    _f_obg = _pool.submit(_onebot_group_map)
                    _f_obf = _pool.submit(_onebot_friend_map)
                    _f_priv = _pool.submit(_private_chat_stats)
                    _f_reg = _pool.submit(_fmbot_req, "GET", "/v1/registry", None, 4.0)
                    raw = _f_raw.result()
                    ob_map = _f_obg.result()
                    ob_friends = _f_obf.result()
                    priv_stats = _f_priv.result()
                    _reg = _f_reg.result() or {}
                _switch_ctx = raw.pop("_switch_ctx", {}) if isinstance(raw, dict) else {}
                aliases = v2._load_group_aliases() if hasattr(v2, "_load_group_aliases") else {}
                hidden = {str(x) for x in (read_state().get("hidden_chats") or [])}
                hl_scopes = set(v2.humanlike_scopes())
                base_items = list(raw.get("items") or raw.get("groups") or [])
                seen_ids = set()
                enriched = []
                for it in base_items:
                    gid = str(it.get("group_id") or "")
                    if not gid or gid in hidden:
                        continue
                    ob = ob_map.get(gid)
                    if (gid in priv_stats or gid in ob_friends) and ob is None:
                        continue
                    seen_ids.add(gid)
                    item = dict(it)
                    if ob is not None:
                        item["in_group"] = True
                        item["platform"] = "qq"
                        item["member_count"] = ob["member_count"]
                        item["max_member_count"] = ob["max_member_count"]
                        if (not item.get("name") or item.get("name") == gid) and ob.get("group_name"):
                            item["name"] = ob["group_name"]
                    else:
                        item["in_group"] = False
                        item["platform"] = "matrix" if (gid.startswith("!") or len(gid) > 13 or gid.startswith("-")) else "history"
                        item["member_count"] = 0
                        item["max_member_count"] = 0
                    item["can_leave"] = bool(item["in_group"] or gid.startswith("!"))
                    enriched.append(item)
                for gid, ob in ob_map.items():
                    if gid not in seen_ids and gid not in hidden:
                        seen_ids.add(gid)
                        enriched.append({
                            "group_id": gid,
                            "name": ob.get("group_name") or gid,
                            "messages": 0,
                            "humanlike": f"qq:group:{gid}" in hl_scopes,
                            "in_group": True,
                            "platform": "qq",
                            "member_count": ob["member_count"],
                            "max_member_count": ob["max_member_count"],
                            "can_leave": True,
                        })
                qq_priv_ids = [uid for uid in ob_friends] + [cid for cid, st in priv_stats.items() if st.get("platform") == "PlatformQQ" and cid not in ob_friends]
                for uid in qq_priv_ids:
                    if not uid or uid in hidden or uid in ob_map or uid in seen_ids:
                        continue
                    seen_ids.add(uid)
                    fr = ob_friends.get(uid) or {}
                    ps = priv_stats.get(uid) or {}
                    name = aliases.get(uid) or fr.get("remark") or fr.get("nickname") or uid
                    enriched.append({
                        "group_id": uid,
                        "name": name,
                        "messages": int(ps.get("messages") or 0),
                        "humanlike": f"qq:private:{uid}" in hl_scopes,
                        "in_group": False,
                        "is_friend": uid in ob_friends,
                        "platform": "private",
                        "member_count": 0,
                        "max_member_count": 0,
                        "can_leave": uid in ob_friends,
                    })
                _reg_groups = _reg.get("groups") or {} if isinstance(_reg, dict) else {}
                _reg_friends = _reg.get("friends") or {} if isinstance(_reg, dict) else {}
                for _it in enriched:
                    _gid = str(_it.get("group_id") or "")
                    _is_priv = _it.get("platform") == "private"
                    if _is_priv:
                        _fr = _reg_friends.get(_gid) or {}
                        if (not _it.get("name") or _it.get("name") == _gid) and (_fr.get("remark") or _fr.get("nickname")):
                            _it["name"] = _fr.get("remark") or _fr.get("nickname")
                        _it["kind"] = "private"
                    else:
                        _rg = _reg_groups.get(_gid) or {}
                        if (not _it.get("name") or _it.get("name") == _gid) and _rg.get("name"):
                            _it["name"] = _rg["name"]
                        _it["kind"] = "group"
                        _it["registry_active"] = _rg.get("active")
                        _it["registry_source"] = _rg.get("source") or ""
                    if not _it.get("name") or _it.get("name") == _gid:
                        _it["name"] = (f"私聊 {_gid}" if _is_priv else f"群聊 {_gid}") if _gid.isdigit() else _gid
                    _it["group_name"] = _it["name"]
                # OneBot 独有群（不在 domain 列表）补齐开关总览字段，与 groups_overview 同口径
                if any(x.get("platform") == "qq" and not x.get("switches") for x in enriched):
                    if isinstance(_switch_ctx, dict) and _switch_ctx:
                        # 复用 groups_overview 已取的 config/behavior，不再外呼。
                        _act2 = {str(x) for x in (_switch_ctx.get("active_groups") or [])}
                        _stash2 = _switch_ctx.get("saved_image") if isinstance(_switch_ctx.get("saved_image"), dict) else {}
                    else:
                        try:
                            with ThreadPoolExecutor(max_workers=2) as _pool2:
                                _f_c2 = _pool2.submit(_fmbot_req, "GET", "/v1/config", None, 4.0)
                                _f_b2 = _pool2.submit(_fmbot_req, "GET", "/v1/behavior/overview", None, 6.0)
                                _cfg2, _beh2 = _f_c2.result(), _f_b2.result()
                            _act2 = {str(x) for x in (_cfg2.get("active_groups") or [])}
                            _stash2 = _beh2.get("saved_image") if isinstance(_beh2.get("saved_image"), dict) else {}
                        except Exception:
                            _act2, _stash2 = set(), {}
                    for _x in enriched:
                        if _x.get("platform") == "qq" and not _x.get("switches"):
                            _g2 = str(_x.get("group_id") or "")
                            _x["switches"] = {
                                "repeat": {"enabled": True, "writable": True},
                                "humanlike": {"enabled": bool(_x.get("humanlike")), "writable": True},
                                "whitelist": {"enabled": _g2 in _act2, "writable": True},
                                "image_stash": {"enabled": bool(_stash2.get(_g2, True)), "writable": True},
                            }
                # 今日消息/最近活跃/FM今日回复（实时归档 room_logs）
                try:
                    import sqlite3 as _sq3
                    _conn = _sq3.connect("file:/fmbot-data/fmbot.db?mode=ro&immutable=1", uri=True, timeout=3)
                    _day_start = datetime.now(timezone(timedelta(hours=8))).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
                    _stats = {}
                    for _conv, _today, _last, _fm in _conn.execute(
                            "SELECT conv_key, SUM(CASE WHEN created_at>=? THEN 1 ELSE 0 END), MAX(created_at), "
                            "SUM(CASE WHEN created_at>=? AND sender_name='FM' THEN 1 ELSE 0 END) "
                            "FROM room_logs GROUP BY conv_key", (_day_start, _day_start)):
                        _stats[str(_conv)] = (int(_today or 0), float(_last or 0), int(_fm or 0))
                    _conn.close()
                except Exception:
                    _stats = {}
                for _it in enriched:
                    _gid = str(_it.get("group_id") or "")
                    _keys = [f"qq_group_{_gid}", f"qq_priv_{_gid}", f"mx_room_{_gid}", _gid]
                    _hit = next((_stats[k] for k in _keys if k in _stats), None)
                    if _hit:
                        _it["today_messages"], _last_ts, _it["fm_replies_today"] = _hit
                        _it["last_at"] = datetime.fromtimestamp(_last_ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if _last_ts else ""
                    if _it.get("platform") == "matrix" and (not _it.get("name") or _it.get("name") == _gid):
                        _it["name"] = "MX魔然" if _gid.startswith("!juVz") else ("FM测试群" if _gid.startswith("!yYDa") else f"Matrix 房间 ·{_gid[-6:]}")
                        _it["group_name"] = _it["name"]
                enriched.sort(key=lambda x: (str(x.get("last_at") or ""), int(x.get("today_messages") or 0)), reverse=True)
                data = {
                    **raw,
                    "items": enriched,
                    "hidden_count": len(hidden),
                    "qq_online_count": len([x for x in enriched if x.get("in_group")]),
                    "private_count": len([x for x in enriched if x.get("platform") == "private"]),
                }
            elif route == "doctor":
                data = v2.doctor_check(fetch_domain, fetch_rpc)
            elif route == "plugins":
                if self.command == "POST":
                    if not self.require_admin():
                        return
                    payload = self.read_json()
                    if not isinstance(payload, dict):
                        raise v2.ApiError("请求体必须是 JSON 对象")
                    data = v2.plugins_set(payload)
                    record_audit("set", "plugins", "agy-bridge", actor)
                else:
                    data = v2.plugins_get()
            elif route == "memory/sleep":
                if self.command != "POST":
                    method_not_allowed("POST")
                    return
                if not self.require_admin():
                    return
                data = v2.memory_sleep(actor)
                record_audit("sleep", "memory", str(data.get("cleaned_files") or 0), actor)
            elif route == "memory/health":
                data = v2.memory_health()
            elif route == "memory/cleanup":
                if self.command != "POST":
                    method_not_allowed("POST")
                    return
                if not self.require_admin():
                    return
                data = v2.memory_cleanup(actor)
                record_audit("cleanup", "memory", str(data.get("removed") or 0), actor)
            elif route == "group/rename":
                if self.command != "POST":
                    method_not_allowed("POST")
                    return
                if not self.require_admin():
                    return
                payload = self.read_json()
                if not isinstance(payload, dict):
                    raise v2.ApiError("请求体必须是 JSON 对象")
                data = v2.group_rename(payload.get("group_id"), payload.get("name"), actor)
                record_audit("rename", "group", str(data.get("group_id") or ""), actor)
            elif route == "group/leave":
                if self.command != "POST":
                    method_not_allowed("POST")
                    return
                if not self.require_admin():
                    return
                payload = self.read_json() or {}
                mode = str(payload.get("mode") or "leave").strip().lower()
                gid = str(payload.get("group_id") or "").strip()
                if mode == "restore_all":
                    with LOCK:
                        st = read_state()
                        st["hidden_chats"] = []
                        write_state(st)
                    record_audit("restore", "groups", "all", actor)
                    data = {"ok": True, "left": False, "note": "已恢复全部隐藏的群与房间"}
                elif not gid:
                    raise v2.ApiError("缺少 group_id")
                elif mode == "hide":
                    with LOCK:
                        st = read_state()
                        hidden = [str(x) for x in (st.get("hidden_chats") or [])]
                        if gid not in hidden:
                            hidden.append(gid)
                        st["hidden_chats"] = hidden
                        write_state(st)
                    record_audit("hide", "group", gid, actor)
                    data = {"ok": True, "left": False, "note": "已从列表隐藏（未退群）"}
                else:
                    ob_map = _onebot_group_map(force=True)
                    ob_friends = _onebot_friend_map(force=True)
                    did_leave = False
                    note = "已移出记录"
                    if gid in ob_map:
                        res = _onebot_ws_call("set_group_leave", {"group_id": int(gid), "is_dismiss": False}, timeout=8.0)
                        if not isinstance(res, dict) or res.get("status") != "ok":
                            raise v2.ApiError(str((res or {}).get("message") or (res or {}).get("wording") or "OneBot 退群未返回 ok"), 502)
                        _ONEBOT_GROUPS_CACHE["ts"] = 0.0
                        _ONEBOT_GROUPS_CACHE["data"] = {}
                        did_leave = True
                        note = f"FM 已正式退出 QQ 群 {gid}"
                    elif gid in ob_friends:
                        res = _onebot_ws_call("delete_friend", {"user_id": int(gid)}, timeout=8.0)
                        if not isinstance(res, dict) or res.get("status") != "ok":
                            raise v2.ApiError(str((res or {}).get("message") or (res or {}).get("wording") or "OneBot 删除好友未返回 ok"), 502)
                        _ONEBOT_FRIENDS_CACHE["ts"] = 0.0
                        _ONEBOT_FRIENDS_CACHE["data"] = {}
                        did_leave = True
                        note = f"FM 已删除好友 {gid}"
                    elif gid.startswith("!"):
                        ok_mx, msg_mx = _matrix_leave_room(gid)
                        if not ok_mx:
                            raise v2.ApiError(msg_mx, 502)
                        did_leave = True
                        note = msg_mx
                    with LOCK:
                        st = read_state()
                        hidden = [str(x) for x in (st.get("hidden_chats") or [])]
                        if gid not in hidden:
                            hidden.append(gid)
                        st["hidden_chats"] = hidden
                        write_state(st)
                    try:
                        cur_hl = v2.humanlike_scopes()
                        rms = {f"qq:group:{gid}", f"qq:private:{gid}"}
                        if any(x in rms for x in cur_hl):
                            v2.humanlike_set_scopes([x for x in cur_hl if x not in rms])
                    except Exception:
                        pass
                    record_audit("leave" if did_leave else "remove", "group", gid, actor)
                    data = {"ok": True, "left": did_leave, "note": note}
            elif route == "group":
                data = v2.group_detail(arg("id"), fetch_domain)
                # QA P2-8：不存在的群以前返回 200（messages:0 + domain 的 online:true），
                # 页面会显示“在线/0 数据”。这里对「不在 domain 群清单且本地无消息」的 id 返回 404。
                group_id = str(arg("id") or "").strip()
                if group_id and not int(data.get("messages") or 0):
                    if group_id not in _known_group_ids(fetch_domain):
                        data.update({"known": False, "online": False})
                        raise v2.ApiError("群不存在：%s（既不在 domain 群清单，也没有聊天记录）" % group_id, 404)
                data["known"] = True
            elif route == "browse/tables":
                data = v2.browse_tables()
            elif route == "browse/rows":
                data = v2.browse_rows(arg("table"), arg("q"), _int_arg(arg("limit", "50"), 50), _int_arg(arg("offset", "0"), 0))
            elif route == "members/all":
                data = v2.all_members(_int_arg(arg("limit", "500"), 500))
            elif route == "actions":
                data = v2.action_catalog()
            elif route == "chats":
                st = read_state()
                hidden = set(str(x) for x in (st.get("hidden_chats") or []))
                pinned = [str(x) for x in (st.get("pinned_chats") or [])]
                unmuted = set(str(x) for x in (st.get("unmuted_chats") or []))
                grp_data = v2.list_groups(fetch_domain) if hasattr(v2, "list_groups") else v2.groups_overview(fetch_domain)
                grp_names = {str(g.get("group_id")): str(g.get("name") or g.get("group_id")) for g in (grp_data.get("items") or grp_data.get("groups") or []) if g.get("group_id") is not None}
                fb_gc = v2._fmbot_req("GET", "/v1/admin/groups/counts")
                if isinstance(fb_gc.get("chats"), list):
                    rows = [
                        {
                            "chat_id": it.get("chat_id"),
                            "kind_key": it.get("kind_key"),
                            "platform_key": it.get("platform_key"),
                            "cnt": it.get("count"),
                            "last_at": it.get("last_at"),
                            "peer_name": it.get("peer_name"),
                            "preview": it.get("preview") or "",
                            "preview_sender": it.get("preview_sender") or "",
                        }
                        for it in fb_gc["chats"]
                    ]
                else:
                    rows = v2._query(
                        "SELECT chat_id, kind_key, platform_key, COUNT(*) AS cnt, MAX(recorded_at) AS last_at, "
                        "MAX(CASE WHEN is_bot=0 AND sender_username != '' THEN sender_username ELSE '' END) AS peer_name "
                        "FROM chat_log WHERE chat_id IS NOT NULL "
                        "GROUP BY chat_id, kind_key, platform_key ORDER BY MAX(id) DESC LIMIT 120"
                    )
                _ob_groups = _onebot_group_map()
                _ob_friends = _onebot_friend_map()
                _reg_names = fb_gc.get("group_names") or {}
                _friend_names = fb_gc.get("friend_names") or {}
                _aliases = v2._load_group_aliases() if hasattr(v2, "_load_group_aliases") else {}
                seen = set()
                items = []
                for r in rows:
                    cid = str(r.get("chat_id") or "").strip()
                    if not cid or cid in hidden or cid in seen:
                        continue
                    seen.add(cid)
                    kk = str(r.get("kind_key") or "")
                    kind = "private" if kk in ("ChatPrivate", "ChatDirect") else "group"
                    if kind == "group":
                        name = (_aliases.get(cid) or (_ob_groups.get(cid) or {}).get("group_name")
                                or _reg_names.get(cid) or grp_names.get(cid) or "")
                        if not name or name == cid:
                            name = f"群聊 {cid}" if cid.isdigit() else cid
                    else:
                        _fr = _ob_friends.get(cid) or {}
                        name = (_aliases.get(cid) or _fr.get("remark") or _fr.get("nickname")
                                or _friend_names.get(cid) or str(r.get("peer_name") or "").strip() or "")
                        if not name or name == cid:
                            name = f"私聊 {cid}" if cid.isdigit() else cid
                    items.append({
                        "chat_id": cid,
                        "name": v5.decode_entities(name),
                        "group_name": v5.decode_entities(name),
                        "kind": kind,
                        "platform": str(r.get("platform_key") or "PlatformQQ"),
                        "count": int(r.get("cnt") or 0),
                        "last_at": str(r.get("last_at") or ""),
                        "preview": v5.decode_entities(str(r.get("preview") or "")),
                        "preview_sender": v5.decode_entities(str(r.get("preview_sender") or "")),
                        "pinned": cid in pinned,
                        "muted": cid not in unmuted,
                        "in_group": cid in _ob_groups if kind == "group" else None,
                        "is_friend": cid in _ob_friends if kind == "private" else None,
                    })
                for cid, name in grp_names.items():
                    if cid not in seen and cid not in hidden:
                        _nm = name if name and name != cid else (f"群聊 {cid}" if str(cid).isdigit() else cid)
                        items.append({"chat_id": cid, "name": _nm, "group_name": _nm, "kind": "group", "platform": "PlatformQQ", "count": 0, "last_at": "", "preview": "", "preview_sender": "", "pinned": cid in pinned, "muted": cid not in unmuted})
                items.sort(key=lambda x: (0 if x.get("pinned") else 1, ), reverse=False)
                # 置顶在前（保持置顶顺序），其余按最近消息
                _pin_rank = {cid: i for i, cid in enumerate(pinned)}
                items.sort(key=lambda x: (0, _pin_rank.get(str(x.get("chat_id")), 999)) if x.get("pinned")
                           else (1, -_parse_ts(x.get("last_at"))))
                data = {"items": items, "hidden_count": len(hidden), "pinned": pinned, "muted_default": True, "unmuted": sorted(unmuted)}
            elif route == "chats/pin" and self.command == "POST":
                if not self.require_admin():
                    return
                payload = self.read_json() or {}
                cid = str(payload.get("chat_id") or "").strip()
                if not cid:
                    raise v2.ApiError("缺少 chat_id")
                with LOCK:
                    st = read_state()
                    pinned = [str(x) for x in (st.get("pinned_chats") or [])]
                    want = payload.get("pinned")
                    if want is None:
                        want = cid not in pinned
                    if want and cid not in pinned:
                        pinned.insert(0, cid)
                    elif not want:
                        pinned = [x for x in pinned if x != cid]
                    st["pinned_chats"] = pinned
                    write_state(st)
                record_audit("pin" if want else "unpin", "chats", cid, actor)
                data = {"ok": True, "pinned": pinned}
            elif route == "chats/members":
                cid = str(arg("chat_id") or arg("chat") or "").strip().split(":")[-1]
                members = []
                if cid.isdigit():
                    res = _onebot_ws_call("get_group_member_list", {"group_id": int(cid)}, timeout=6.0)
                    raw_list = (res or {}).get("data") if isinstance(res, dict) else None
                    if isinstance(raw_list, list):
                        for it in raw_list:
                            if not isinstance(it, dict):
                                continue
                            uid = str(it.get("user_id") or "")
                            if uid:
                                members.append({"user_id": uid,
                                                "name": v5.decode_entities(str(it.get("card") or it.get("nickname") or uid)),
                                                "nickname": v5.decode_entities(str(it.get("nickname") or "")),
                                                "role": str(it.get("role") or "")})
                data = {"members": members, "count": len(members)}
            elif route == "owner":
                oid, src = _resolve_owner_id()
                data = {"ok": bool(oid), "owner_id": oid, "source": src,
                        "error": "" if oid else "未在 fmbot 配置中找到主人 QQ，请在私聊列表中手动选择"}
            elif route == "link-preview":
                data = _link_preview(arg("url"))
            elif route == "chats/mute" and self.command == "POST":
                if not self.require_admin():
                    return
                payload = self.read_json() or {}
                cid = str(payload.get("chat_id") or "").strip()
                if not cid:
                    raise v2.ApiError("缺少 chat_id")
                with LOCK:
                    st = read_state()
                    unmuted = [str(x) for x in (st.get("unmuted_chats") or [])]
                    want = payload.get("muted")
                    if want is None:
                        want = cid in unmuted
                    if want:
                        unmuted = [x for x in unmuted if x != cid]
                    elif cid not in unmuted:
                        unmuted.append(cid)
                    st["unmuted_chats"] = unmuted
                    write_state(st)
                record_audit("mute" if want else "unmute", "chats", cid, actor)
                data = {"ok": True, "muted": bool(want), "muted_default": True, "unmuted": unmuted}
            elif route == "chats/delete" and self.command == "POST":
                if not self.require_admin():
                    return
                payload = self.read_json() or {}
                cid = str(payload.get("chat_id") or "").strip()
                act = str(payload.get("action") or "hide").strip()
                with LOCK:
                    st = read_state()
                    hidden = [str(x) for x in (st.get("hidden_chats") or [])]
                    if act == "restore_all":
                        hidden = []
                    elif cid and cid not in hidden:
                        hidden.append(cid)
                    st["hidden_chats"] = hidden
                    write_state(st)
                record_audit("delete" if act != "restore_all" else "restore", "chats", cid or "all", actor)
                data = {"ok": True, "hidden_count": len(hidden)}
            elif route == "actions/run" and self.command == "POST":
                payload = self.read_json(self.READ_JSON_IMAGE_MAX_BYTES) or {}
                action_name = str(payload.get("name") or "")
                if action_name == "send_message":
                    chat_id_raw = str(payload.get("chat_id") or "").strip()
                    text_raw = str(payload.get("text") or "").strip()
                    chat_kind = str(payload.get("kind") or "group").strip().lower()
                    if chat_id_raw == "owner":
                        chat_kind = "private"
                        _oid, _osrc = _resolve_owner_id()
                        chat_id_raw = _oid
                        if not chat_id_raw:
                            data = {"ok": False, "error": "未在 fmbot 配置中找到主人 QQ，请手动选择私聊对象"}
                    _message, _compose_err = _compose_send_message(payload)
                    if not chat_id_raw:
                        data = {"ok": False, "error": (data or {}).get("error") if isinstance(data, dict) and data.get("error") else "缺少 chat_id"}
                    elif _compose_err:
                        data = {"ok": False, "error": _compose_err}
                    elif not chat_id_raw.split(":")[-1].isdigit():
                        data = {"ok": False, "error": "chat_id 必须是数字 QQ/群号"}
                    elif payload.get("dry_run") or payload.get("simulate"):
                        _preview = re.sub(r"base64://[A-Za-z0-9+/=]{40,}", "base64://<图片数据已省略>", _message)
                        data = {"ok": True, "simulated": True, "chat_id": chat_id_raw, "kind": chat_kind,
                                "message_preview": _preview[:2000],
                                "note": "模拟发送：未调用 OneBot，未往任何群/私聊发消息"}
                    else:
                        _gid = int(chat_id_raw.split(":")[-1])
                        if chat_kind == "private":
                            _res = _onebot_ws_call("send_private_msg", {"user_id": _gid, "message": _message}, timeout=15.0)
                        else:
                            _res = _onebot_ws_call("send_group_msg", {"group_id": _gid, "message": _message}, timeout=15.0)
                        if not isinstance(_res, dict) or _res.get("status") != "ok":
                            data = {"ok": False, "error": str((_res or {}).get("message") or (_res or {}).get("wording") or "OneBot 发送未返回 ok"), "result": _res}
                        else:
                            record_audit("send", "qq_" + chat_kind, str(_gid), actor)
                            _record_text = text_raw or ("[图片]" if payload.get("image_base64") or payload.get("image_url") else _message)
                            _sent_row = _admin_sent_record(chat_id_raw, chat_kind, _record_text, _res)
                            data = {"ok": True, "result": _res, "recorded": True, "sent": _sent_row}
                else:
                    data = v2.run_action(action_name, payload, None)
            elif route == "novels":
                # v4：加 30s 缓存 + q 关键字搜索 / 分页（domain /novel/stats 是 POST，缓存 30s）
                data = v4.novels_cached(fetch_domain, arg("q"), arg("limit", "20"), arg("offset", "0"))
            elif route == "novel":
                data = v4.novel_detail_cached(fetch_domain, arg("id"), arg("offset", "0"), arg("limit", "200"))
            # ── v3: 配置编辑（A）──────────────────────────────────────────
            elif route == "config/toml":
                if self.command == "POST":
                    if not self.require_admin():
                        return
                    payload = self.read_json()
                    if not isinstance(payload, dict):
                        raise v2.ApiError("请求体必须是 JSON 对象")
                    if isinstance(payload.get("content"), str) and "***masked***" in payload["content"]:
                        raise v2.ApiError("内容含脱敏占位符 ***masked***，已拦截保存，避免覆盖真实密钥", 400)
                    data = v2.config_toml_write(payload.get("content"), actor)
                    record_audit("save", "config.toml", str(data.get("sha256") or "")[:12], actor)
                elif self.command == "GET":
                    session_ro = self.current_session() or {}
                    data = v2.config_toml_read()
                    if not session_ro.get("is_admin"):
                        data = _mask_config_payload(data)
                        data["readonly"] = True
                        data["valid"] = False
                        data["parse_error"] = "只读会话：敏感值已脱敏，内容不可直接保存（管理员登录后可编辑）"
                else:
                    method_not_allowed("GET, POST")
                    return
            # ── v3: 记忆 / 人设文件（B）──────────────────────────────────
            elif route == "memory/tree":
                data = v2.memory_tree(arg("path"))
            elif route == "memory/file":
                if self.command == "POST":
                    if not self.require_admin():
                        return
                    payload = self.read_json()
                    if not isinstance(payload, dict):
                        raise v2.ApiError("请求体必须是 JSON 对象")
                    data = v2.memory_file_write(payload.get("path") or arg("path"),
                                                payload.get("content"), actor)
                    record_audit("save", "memory", str(data.get("path") or ""), actor)
                elif self.command == "DELETE":
                    if not self.require_admin():
                        return
                    data = v2.memory_file_delete(arg("path"), actor)
                    record_audit("delete", "memory", str(data.get("path") or ""), actor)
                elif self.command == "GET":
                    data = v2.memory_file_read(arg("path"))
                else:
                    method_not_allowed("GET, POST, DELETE")
                    return
            elif route == "memory/delete":
                if self.command != "POST":
                    method_not_allowed("POST")
                    return
                if not self.require_admin():
                    return
                payload = self.read_json()
                if not isinstance(payload, dict):
                    raise v2.ApiError("请求体必须是 JSON 对象")
                data = v2.memory_file_delete(payload.get("path") or arg("path"), actor)
                record_audit("delete", "memory", str(data.get("path") or ""), actor)
            # ── v3: 模型（C）────────────────────────────────────────────
            elif route == "models":
                data = v2.models_overview(fetch_rpc)
            elif route == "models/apifuli":
                if self.command == "POST":
                    if not self.require_admin():
                        return
                    payload = self.read_json()
                    if not isinstance(payload, dict):
                        raise v2.ApiError("请求体必须是 JSON 对象")
                    data = v2.apifuli_save(payload.get("api_key"), payload.get("model"))
                    record_audit("save", "model", "apifuli", actor)
                elif self.command == "GET":
                    data = v2.apifuli_status(fetch_models=arg("models").lower() in {"1", "true", "yes"})
                else:
                    method_not_allowed("GET, POST")
                    return
            elif route == "models/apifuli/speedtest":
                if self.command != "POST":
                    method_not_allowed("POST")
                    return
                if not self.require_admin():
                    return
                payload = self.read_json()
                data = v2.apifuli_speedtest((payload or {}).get("models") if isinstance(payload, dict) else None)
            elif route == "models/apifuli/nightly":
                if self.command == "POST":
                    if not self.require_admin():
                        return
                    payload = self.read_json()
                    data = v2.apifuli_nightly_update(payload if isinstance(payload, dict) else {})
                    record_audit("update", "model", "apifuli-nightly", actor)
                elif self.command == "GET":
                    data = v2.apifuli_nightly_status()
                else:
                    method_not_allowed("GET, POST")
                    return
            elif route == "models/switch":
                if self.command != "POST":
                    method_not_allowed("POST")
                    return
                if not self.require_admin():
                    return
                payload = self.read_json()
                if not isinstance(payload, dict):
                    raise v2.ApiError("请求体必须是 JSON 对象")
                provider = str(payload.get("provider") or "").strip()
                effort = str(payload.get("effort") or "").strip()
                model_id = str(payload.get("model_id") or "").strip()
                data = v2.models_switch(
                    provider, effort,
                    lambda method, params=None: fetch_rpc(method, params, timeout=45.0),
                    model_id=model_id,
                )
                record_audit("switch", "model",
                             provider + (":" + effort if effort else ""), actor)
            # ── v3: 群能力（D，代理 fm-domain）──────────────────────────
            elif route == "group/capability":
                if self.command == "POST":
                    if not self.require_admin():
                        return
                    payload = self.read_json()
                    if not isinstance(payload, dict):
                        raise v2.ApiError("请求体必须是 JSON 对象")
                    group_id = str(payload.get("group_id") or payload.get("id") or "").strip()
                    capability = str(payload.get("capability") or payload.get("feature") or "").strip()
                    enabled = payload.get("enabled")
                    data = v2.group_capability_write(group_id, capability, enabled,
                                                     fetch_domain, proxy_domain_post)
                    record_audit("set", "capability", group_id + ":" + capability, actor)
                elif self.command == "GET":
                    data = v2.group_capability_read(arg("id") or arg("group_id"), fetch_domain)
                else:
                    method_not_allowed("GET, POST")
                    return
            # ── v3: 运维监控（E）────────────────────────────────────────
            elif route == "ops/logs":
                # v4：grep 过滤、最多 500 行、12s 缓存（QA P1-3：冷启 20.9~29.6s）
                data = v4.ops_logs_v2(arg("tail", "200"), arg("since"), arg("grep"),
                                      arg("wait", "1"), arg("force"))
            elif route == "ops/metrics":
                # v4：15s 缓存 + 后台刷新（QA P1-2：之前恒 3.0s 无缓存）
                data = v4.ops_metrics_cached(arg("wait", "1"), arg("force"))
            elif route == "ops/images":
                data = v2.ops_images(arg("live").lower() in {"1", "true", "yes", "on"})
            elif route == "ops/cron":
                # v4：只读 crontab（解析成 schedule/command）+ 15s 缓存；cron_set 未实现→501
                data = v4.ops_cron_list(arg("wait", "1"), arg("force"))
            elif route == "ops/audit":
                data = v2.ops_audit_summary()
            elif route == "ops/result":
                data = v2.ops_result_view(arg("request_id"))
            elif route == "ops/rollback":
                if self.command != "POST":
                    method_not_allowed("POST")
                    return
                if not self.require_admin():
                    return
                payload = self.read_json()
                if not isinstance(payload, dict):
                    raise v2.ApiError("请求体必须是 JSON 对象")
                # v4：真实安全回滚（宿主机代理 stop→rename→run→健康检查→失败自动恢复），
                # 必须带 confirm:true；返回结果里带 result_file 路径供审计。
                data = v4.ops_rollback_safe(
                    payload.get("image"),
                    payload.get("confirm"),
                    payload.get("keep_old", True),
                )
                record_audit("rollback", "ops", str(payload.get("image") or ""), actor)
            # ── v3: 导出 CSV（F）────────────────────────────────────────
            elif route == "export/chat":
                if self.command != "GET":
                    method_not_allowed("GET")
                    return
                days = _int_arg(arg("days", "7"), 7)
                chat_id = arg("chat")
                record_audit("export", "chat", "days=%d;chat=%s" % (days, chat_id or "-"), actor)
                self.stream_csv(
                    v2.export_chat_csv(days, chat_id),
                    "fm-chat-%s.csv" % time.strftime("%Y%m%d-%H%M%S"),
                )
                return
            elif route == "export/audit":
                if self.command != "GET":
                    method_not_allowed("GET")
                    return
                days = _int_arg(arg("days", "7"), 7)
                record_audit("export", "audit", "days=%d" % days, actor)
                self.stream_csv(
                    v2.export_audit_csv(read_state().get("audit") or [], days),
                    "fm-audit-%s.csv" % time.strftime("%Y%m%d-%H%M%S"),
                )
                return
            # ── v3: 备份（G）────────────────────────────────────────────
            elif route == "backup/list":
                data = v2.backup_list()
            elif route == "backup/create":
                if self.command != "POST":
                    method_not_allowed("POST")
                    return
                if not self.require_admin():
                    return
                payload = self.read_json()
                if not isinstance(payload, dict):
                    raise v2.ApiError("请求体必须是 JSON 对象")
                database = str(payload.get("db") or "bot").strip().lower()
                if database == "bot":
                    data = v2.backup_create_bot(actor)
                elif database == "domain":
                    data = v2.backup_create_domain(actor)
                elif database == "all":
                    data = v2.backup_create_all(actor)
                else:
                    raise v2.ApiError("db 只支持 bot / domain / all", 400)
                record_audit("backup", database, str(data.get("file") or ""), actor)
            # ── v3: 日志流 SSE（H）─────────────────────────────────────
            elif route == "logs/stream":
                if self.command != "GET":
                    method_not_allowed("GET")
                    return
                self.handle_logs_stream(arg("tail", "100"), arg("since"), arg("seconds", "180"))
                return
            # ── v3: 自检矩阵（I）────────────────────────────────────────
            elif route == "selftest":
                self.handle_selftest()
                return
            # ── v3: 会话与 Token（J）───────────────────────────────────
            elif route == "sessions":
                if not self.require_admin():
                    return
                data = list_admin_sessions(self.current_session())
            elif route == "tokens":
                if not self.require_admin():
                    return
                data = list_admin_tokens()
            elif route == "tokens/revoke":
                if self.command != "POST":
                    method_not_allowed("POST")
                    return
                if not self.require_admin():
                    return
                payload = self.read_json()
                if not isinstance(payload, dict):
                    raise v2.ApiError("请求体必须是 JSON 对象")
                token_id = str(payload.get("id") or "").strip()
                if not token_id:
                    raise v2.ApiError("缺少 id（token id）")
                revoked = revoke_admin_token(token_id)
                if revoked is None:
                    raise v2.ApiError("Token 不存在：" + token_id, 404)
                record_audit("revoke", "tokens", token_id, actor)
                data = revoked
            # ── v3: 通用只读 domain 代理（前端不用猜 old proxy 名字）────
            elif route == "domain":
                if self.command != "GET":
                    method_not_allowed("GET")
                    return
                extra = {key: values[0] for key, values in query.items()
                         if key != "path" and values}
                try:
                    data = domain_proxy_get(arg("path"), urlencode(extra))
                except ValueError as exc:
                    raise v2.ApiError(str(exc), 400)
                except PermissionError as exc:
                    raise v2.ApiError(str(exc), 403)
                except RuntimeError as exc:
                    raise v2.ApiError(str(exc), 502)
            elif route.startswith("douyin/"):
                raise v2.ApiError("抖音功能已下线", 410)
            elif route.startswith("bili/"):
                def _bili_call(sub_path: str, method: str = "GET", payload: dict | None = None, timeout: float = 20.0) -> dict:
                    raw_body = json.dumps(payload or {}).encode("utf-8") if method == "POST" else None
                    hdrs = {"Content-Type": "application/json"} if method == "POST" else {}
                    req = Request("http://172.20.0.1:18790" + sub_path, data=raw_body, headers=hdrs, method=method)
                    try:
                        return json.loads(urlopen(req, timeout=timeout).read().decode("utf-8"))
                    except HTTPError as exc:
                        err_body = exc.read().decode("utf-8", "ignore")
                        try:
                            err_json = json.loads(err_body)
                            raise v2.ApiError(err_json.get("error") or err_json.get("message") or err_body, exc.code)
                        except v2.ApiError:
                            raise
                        except Exception:
                            raise v2.ApiError(err_body or str(exc), exc.code)

                if route == "bili/status":
                    live = arg("live") in ("1", "true")
                    data = _bili_call("/login/status" + ("?live=1" if live else ""), "GET", timeout=15.0)
                elif route == "bili/poll":
                    data = _bili_call("/login/poll", "GET", timeout=15.0)
                elif route == "bili/login":
                    if self.command != "POST":
                        method_not_allowed("POST")
                        return
                    if not self.require_admin():
                        return
                    data = _bili_call("/login/start", "POST", {}, timeout=15.0)
                elif route == "bili/logout":
                    if self.command != "POST":
                        method_not_allowed("POST")
                        return
                    if not self.require_admin():
                        return
                    data = _bili_call("/logout", "POST", {}, timeout=15.0)
                elif route == "bili/cookies/import":
                    if self.command != "POST":
                        method_not_allowed("POST")
                        return
                    if not self.require_admin():
                        return
                    data = _bili_call("/cookies/import", "POST", self.read_json() or {}, timeout=20.0)
                elif route == "bili/browse":
                    if self.command != "POST":
                        method_not_allowed("POST")
                        return
                    if not self.require_admin():
                        return
                    data = _bili_call("/browse", "POST", self.read_json() or {}, timeout=55.0)
                elif route == "bili/history":
                    qs = urlencode({k: v[0] for k, v in query.items() if k in ("source", "limit", "lite") and v})
                    data = _bili_call("/history" + (("?" + qs) if qs else ""), "GET", timeout=15.0)
                elif route == "bili/cover":
                    fname = re.sub(r"[^A-Za-z0-9_.-]", "", arg("file"))
                    if not fname:
                        raise v2.ApiError("缺少封面文件名", 400)
                    u = "http://172.20.0.1:18790/history/cover?" + urlencode({"file": fname})
                    try:
                        raw_img = urlopen(Request(u, method="GET"), timeout=10.0).read()
                    except HTTPError as exc:
                        raise v2.ApiError("封面不存在", exc.code)
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "image/jpeg")
                    self.send_header("Cache-Control", "public, max-age=86400")
                    self.send_header("Content-Length", str(len(raw_img)))
                    self.end_headers()
                    self.wfile.write(raw_img)
                    return
                elif route == "bili/history/delete":
                    if self.command != "POST":
                        method_not_allowed("POST")
                        return
                    if not self.require_admin():
                        return
                    data = _bili_call("/history/delete", "POST", self.read_json() or {}, timeout=15.0)
                elif route == "bili/auto/config":
                    if self.command == "POST":
                        if not self.require_admin():
                            return
                        data = _bili_call("/auto/config", "POST", self.read_json() or {}, timeout=15.0)
                    else:
                        data = _bili_call("/auto/config", "GET", timeout=15.0)
                elif route == "bili/auto/run":
                    if self.command != "POST":
                        method_not_allowed("POST")
                        return
                    if not self.require_admin():
                        return
                    data = _bili_call("/auto/run", "POST", {}, timeout=15.0)
                elif route == "bili/action/comment":
                    if self.command != "POST":
                        method_not_allowed("POST")
                        return
                    if not self.require_admin():
                        return
                    data = _bili_call("/action/comment", "POST", self.read_json() or {}, timeout=20.0)
                elif route == "bili/profile":
                    if self.command == "POST":
                        if not self.require_admin():
                            return
                        data = _bili_call("/profile", "POST", self.read_json() or {}, timeout=15.0)
                    else:
                        data = _bili_call("/profile", "GET", timeout=15.0)
                elif route in ("bili/action/like", "bili/action/fav"):
                    if self.command != "POST":
                        method_not_allowed("POST")
                        return
                    if not self.require_admin():
                        return
                    data = _bili_call("/" + route.split("/", 1)[1], "POST", self.read_json() or {}, timeout=25.0)
                elif route == "bili/bangumi/list":
                    data = _bili_call("/bangumi/list", "GET", timeout=15.0)
                elif route == "bili/bangumi/search":
                    data = _bili_call("/bangumi/search?" + urlencode({"q": arg("q")}), "GET", timeout=20.0)
                elif route == "bili/bangumi/timeline":
                    data = _bili_call("/bangumi/timeline", "GET", timeout=20.0)
                elif route in ("bili/bangumi/add", "bili/bangumi/check", "bili/bangumi/auto_pick"):
                    if self.command != "POST":
                        method_not_allowed("POST")
                        return
                    if not self.require_admin():
                        return
                    data = _bili_call("/" + route.split("/", 1)[1], "POST", self.read_json() or {}, timeout=40.0)
                elif route == "bili/bangumi/watch":
                    if self.command != "POST":
                        method_not_allowed("POST")
                        return
                    if not self.require_admin():
                        return
                    data = _bili_call("/bangumi/watch", "POST", self.read_json() or {}, timeout=60.0)
                elif route == "bili/weekly/list":
                    data = _bili_call("/weekly/list", "GET", timeout=15.0)
                elif route == "bili/weekly/generate":
                    if self.command != "POST":
                        method_not_allowed("POST")
                        return
                    if not self.require_admin():
                        return
                    data = _bili_call("/weekly/generate", "POST", self.read_json() or {}, timeout=70.0)
                elif route == "bili/dm/list":
                    data = _bili_call("/dm/list", "GET", timeout=15.0)
                elif route == "bili/dm/poll":
                    if self.command != "POST":
                        method_not_allowed("POST")
                        return
                    if not self.require_admin():
                        return
                    data = _bili_call("/dm/poll", "POST", {}, timeout=40.0)
                elif route == "bili/dynsync/list":
                    data = _bili_call("/dynsync/list", "GET", timeout=15.0)
                elif route == "bili/dynsync/poll":
                    if self.command != "POST":
                        method_not_allowed("POST")
                        return
                    if not self.require_admin():
                        return
                    data = _bili_call("/dynsync/poll", "POST", {}, timeout=40.0)
                elif route == "bili/cmt/list":
                    data = _bili_call("/cmt/list", "GET", timeout=15.0)
                elif route == "bili/cmt/poll":
                    if self.command != "POST":
                        method_not_allowed("POST")
                        return
                    if not self.require_admin():
                        return
                    data = _bili_call("/cmt/poll", "POST", {}, timeout=40.0)
                elif route == "bili/share/preview":
                    data = _bili_call("/share/preview", "GET", timeout=15.0)
                elif route in ("bili/dream/state", "bili/dream/list"):
                    data = _bili_call("/dream/state", "GET", timeout=15.0)
                elif route == "bili/dream/config":
                    if self.command != "POST":
                        method_not_allowed("POST")
                        return
                    if not self.require_admin():
                        return
                    data = _bili_call("/dream/config", "POST", self.read_json() or {}, timeout=15.0)
                elif route == "bili/dream/generate":
                    if self.command != "POST":
                        method_not_allowed("POST")
                        return
                    if not self.require_admin():
                        return
                    data = _bili_call("/dream/generate", "POST", {}, timeout=70.0)
                elif route == "bili/action/dynamic":
                    if self.command != "POST":
                        method_not_allowed("POST")
                        return
                    if not self.require_admin():
                        return
                    data = _bili_call("/action/dynamic", "POST", self.read_json() or {}, timeout=20.0)
                else:
                    raise v2.ApiError(f"未知 B 站接口: {route}", 404)
            elif route.startswith("world/"):
                def _world_call(sub_path: str, method: str = "GET", payload: dict | None = None, timeout: float = 20.0) -> dict:
                    raw_body = json.dumps(payload or {}).encode("utf-8") if method == "POST" else None
                    hdrs = {"Content-Type": "application/json"} if method == "POST" else {}
                    req = Request("http://172.20.0.1:18791" + sub_path, data=raw_body, headers=hdrs, method=method)
                    try:
                        return json.loads(urlopen(req, timeout=timeout).read().decode("utf-8"))
                    except HTTPError as exc:
                        err_body = exc.read().decode("utf-8", "ignore")
                        raise v2.ApiError(err_body or str(exc), exc.code)

                if route == "world/state":
                    data = _world_call("/state", "GET", timeout=15.0)
                elif route == "world/diary":
                    qs = urlencode({k: v[0] for k, v in query.items() if k in ("limit",) and v})
                    data = _world_call("/diary" + (("?" + qs) if qs else ""), "GET", timeout=12.0)
                elif route == "world/search":
                    q = arg("q")
                    multi = arg("multi", "0")
                    data = _world_call("/search?" + urlencode({"q": q, "multi": multi}), "GET", timeout=15.0)
                elif route == "world/go":
                    if self.command != "POST":
                        method_not_allowed("POST")
                        return
                    if not self.require_admin():
                        return
                    data = _world_call("/go", "POST", self.read_json() or {}, timeout=25.0)
                elif route == "world/step":
                    if self.command != "POST":
                        method_not_allowed("POST")
                        return
                    if not self.require_admin():
                        return
                    data = _world_call("/step", "POST", self.read_json() or {}, timeout=20.0)
                elif route == "world/config":
                    if self.command == "POST":
                        if not self.require_admin():
                            return
                        data = _world_call("/config", "POST", self.read_json() or {}, timeout=12.0)
                    else:
                        data = _world_call("/config", "GET", timeout=12.0)
                elif route == "world/share_food":
                    if self.command != "POST":
                        method_not_allowed("POST")
                        return
                    if not self.require_admin():
                        return
                    data = _world_call("/share_food_now", "POST", self.read_json() or {}, timeout=115.0)
                elif route in ("world/snapshot.png", "world/tile", "world/wiki_img"):
                    if route == "world/snapshot.png":
                        sub = "/snapshot.png"
                    elif route == "world/tile":
                        sub = "/tile?" + urlencode({k: v[0] for k, v in query.items() if k in ("x", "y", "z", "style") and v})
                    else:
                        sub = "/wiki_img?" + urlencode({k: v[0] for k, v in query.items() if k in ("url", "idx") and v})
                    try:
                        with urlopen(Request("http://172.20.0.1:18791" + sub, method="GET"), timeout=12.0) as resp:
                            raw_img = resp.read()
                            ctype = resp.headers.get("Content-Type") or "image/png"
                    except HTTPError as exc:
                        raise v2.ApiError("地图图片加载失败", exc.code)
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", ctype)
                    self.send_header("Cache-Control", "no-store" if route == "world/snapshot.png" else "public, max-age=604800")
                    self.send_header("Content-Length", str(len(raw_img)))
                    self.end_headers()
                    self.wfile.write(raw_img)
                    return
                else:
                    raise v2.ApiError(f"未知世界地图接口: {route}", 404)
            # ══ v4: A. 分析类（sqlite chat_log / audit_log）═════════════════
            elif route == "analytics/messages":
                data = v4.analytics_messages(arg("days", "14"))
            elif route == "analytics/groups":
                data = v4.analytics_groups(arg("days", "30"), arg("limit", "50"), fetch_domain)
            elif route == "analytics/senders":
                data = v4.analytics_senders(arg("days", "7"), arg("limit", "20"), fetch_domain)
            elif route == "analytics/latency":
                data = v4.analytics_latency(arg("days", "7"))
            elif route == "analytics/tokens":
                data = v4.analytics_tokens(arg("days", "7"))
            # ══ v4: B. 内容管理（代理 fm-domain + TTL 缓存）════════════════
            elif route == "library":
                data = v4.library_list(fetch_domain, arg("limit", "20"), arg("offset", "0"),
                                       arg("q"), arg("difficulty"), arg("group_id"), arg("category"))
            elif route == "library/text":
                data = v4.library_text(fetch_domain, arg("id"))
            elif route == "contests":
                data = v4.contests(fetch_domain)
            elif route == "contest/today_detail":
                qs = urlencode({
                    "contest": arg("contest"),
                    "label": arg("label"),
                    "group_id": arg("group_id"),
                    "group_name": arg("group_name"),
                    "date": arg("date"),
                })
                res_ct = fetch_domain("/contest/text?" + qs)
                data = res_ct.get("data") if isinstance(res_ct, dict) and isinstance(res_ct.get("data"), dict) else res_ct
            elif route == "members/leaderboard":
                data = v4.members_leaderboard(fetch_domain, arg("days", "7"), arg("limit", "20"),
                                              arg("group_id"), arg("metric"))
            # ══ v4: C. 运维增强（宿主机 ops-agent v2）═════════════════════
            elif route == "ops/stats":
                data = v4.ops_stats(arg("wait", "1"), arg("force"))
            elif route == "ops/cron-set":
                if self.command != "POST":
                    method_not_allowed("POST")
                    return
                if not self.require_admin():
                    return
                payload = self.read_json()
                if not isinstance(payload, dict):
                    raise v2.ApiError("请求体必须是 JSON 对象")
                data = v4.ops_cron_set(payload.get("line") or arg("line"))
            elif route == "ops/config-backup":
                if self.command != "POST":
                    method_not_allowed("POST")
                    return
                if not self.require_admin():
                    return
                data = v4.ops_config_backup()
                record_audit("backup", "config.toml", str(data.get("file") or ""), actor)
            # ══ v4.1: QQ 登录面板（snowluma / OneBot 3001）═════════════════
            elif route == "qq/status":
                # 10s 缓存 + ?force=1；宿主机代理采集一次 ~0.3s（含 6 万行日志解析）
                data = v4.qq_status(arg("force"))
                try:
                    raw = _onebot_ws_call("get_login_info", timeout=2.5)
                    info = raw.get("data") if isinstance(raw, dict) and isinstance(raw.get("data"), dict) else raw
                    if isinstance(info, dict) and info.get("user_id"):
                        data = dict(data)
                        data["login_info"] = {
                            "user_id": str(info.get("user_id") or ""),
                            "nickname": str(info.get("nickname") or ""),
                        }
                        if not data.get("uin"):
                            data["uin"] = str(info.get("user_id") or "")
                except Exception:
                    pass
                try:
                    gmap = _onebot_group_map()
                    if gmap:
                        data = dict(data)
                        data["groups"] = len(gmap)
                        data["groups_source"] = "onebot:get_group_list"
                        data["warnings"] = [w for w in (data.get("warnings") or []) if "群数量" not in str(w)]
                except Exception:
                    pass
            elif route == "qzone/status":
                live = arg("live") in ("1", "true")
                u = "http://172.20.0.1:18788/qzone/status" + ("?live=1" if live else "")
                try:
                    data = json.loads(urlopen(Request(u, method="GET"), timeout=25.0).read().decode("utf-8"))
                except Exception as exc:
                    raise v2.ApiError(f"读取 QQ 空间状态失败：{exc}", 502)
            elif route == "qzone/img":
                fname = re.sub(r"[^A-Za-z0-9_.-]", "", arg("file"))
                if not fname:
                    raise v2.ApiError("缺少图片文件名", 400)
                u = f"http://172.20.0.1:18788/qzone/img/{fname}"
                try:
                    raw_img = urlopen(Request(u, method="GET"), timeout=10.0).read()
                except Exception as exc:
                    raise v2.ApiError("空间图片不存在", 404)
                ctype = "image/jpeg" if fname.lower().endswith((".jpg", ".jpeg")) else ("image/webp" if fname.lower().endswith(".webp") else "image/png")
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", ctype)
                self.send_header("Cache-Control", "public, max-age=86400")
                self.send_header("Content-Length", str(len(raw_img)))
                self.end_headers()
                self.wfile.write(raw_img)
                return
            elif route in ("qzone/config", "qzone/publish", "qzone/auto/run", "qzone/delete"):
                if self.command != "POST":
                    method_not_allowed("POST")
                    return
                if not self.require_admin():
                    return
                payload = self.read_json() or {}
                tmo = 95.0 if route in ("qzone/publish", "qzone/auto/run") else 25.0
                req = Request(
                    f"http://172.20.0.1:18788/{route}",
                    data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                try:
                    data = json.loads(urlopen(req, timeout=tmo).read().decode("utf-8"))
                except HTTPError as exc:
                    err_body = exc.read().decode("utf-8", errors="ignore")
                    try:
                        err_j = json.loads(err_body)
                        raise v2.ApiError(str(err_j.get("error") or err_body), exc.code)
                    except v2.ApiError:
                        raise
                    except Exception:
                        raise v2.ApiError(err_body or str(exc), exc.code)
                record_audit("update", route, str((payload or {}).get("tid") or (payload or {}).get("content") or "config")[:60], actor)
            elif route == "proxy/status":
                req = Request("http://172.20.0.1:18788/proxy/status", method="GET")
                data = json.loads(urlopen(req, timeout=8.0).read().decode("utf-8"))
            elif route == "proxy/subscription":
                req = Request("http://172.20.0.1:18788/proxy/subscription", method="GET")
                data = json.loads(urlopen(req, timeout=5.0).read().decode("utf-8"))
                _sess = self.current_session() or {}
                data = v5.mask_subscription(data, bool(_sess.get("is_admin")))
            elif route == "proxy/subscription/update":
                if self.command != "POST":
                    method_not_allowed("POST")
                    return
                if not self.require_admin():
                    return
                payload = self.read_json() or {}
                sub_url = str(payload.get("url") or "").strip()
                req = Request(
                    "http://172.20.0.1:18788/proxy/subscription/update",
                    data=json.dumps({"url": sub_url}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                data = json.loads(urlopen(req, timeout=25.0).read().decode("utf-8"))
                record_audit("update", "proxy:subscription", v5.mask_url(sub_url) if sub_url else "saved", actor)
            elif route == "proxy/delay":
                if self.command != "POST":
                    method_not_allowed("POST")
                    return
                if not self.require_admin():
                    return
                payload = self.read_json() or {}
                req = Request(
                    "http://172.20.0.1:18788/proxy/delay",
                    data=json.dumps({
                        "name": str(payload.get("name") or ""),
                        "mode": str(payload.get("mode") or "both"),
                    }).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                data = json.loads(urlopen(req, timeout=35.0).read().decode("utf-8"))
            elif route == "proxy/select":
                if self.command != "POST":
                    method_not_allowed("POST")
                    return
                if not self.require_admin():
                    return
                payload = self.read_json() or {}
                node_name = str(payload.get("name") or "").strip()
                group_name = str(payload.get("group") or "gemini").strip()
                if not node_name:
                    self.send_error_json(HTTPStatus.BAD_REQUEST, "缺少节点名称")
                    return
                req = Request(
                    "http://172.20.0.1:18788/proxy/select",
                    data=json.dumps({"name": node_name, "group": group_name}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                try:
                    data = json.loads(urlopen(req, timeout=8.0).read().decode("utf-8"))
                except HTTPError as exc:
                    err_body = exc.read().decode("utf-8", errors="ignore")
                    try:
                        err_j = json.loads(err_body)
                        raise v2.ApiError(str(err_j.get("error") or err_body), exc.code)
                    except v2.ApiError:
                        raise
                    except Exception:
                        raise v2.ApiError(err_body or str(exc), exc.code)
                record_audit("select", f"proxy:{group_name}", node_name, actor)
            elif route == "proxy/test":
                if self.command != "POST":
                    method_not_allowed("POST")
                    return
                if not self.require_admin():
                    return
                payload = self.read_json() or {}
                target = str(payload.get("target") or "all").strip()
                req = Request(
                    "http://172.20.0.1:18788/proxy/test",
                    data=json.dumps({"target": target}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                data = json.loads(urlopen(req, timeout=30.0).read().decode("utf-8"))
                record_audit("test", f"proxy:{target}", "verify", actor)
            elif route == "models/quota":
                data = _collect_models_quota(force=(arg("force") == "1"))
            elif route == "models/accounts":
                qs_f = "?force=1" if arg("force") == "1" else ""
                data = json.loads(urlopen(Request(f"http://172.20.0.1:18788/accounts/status{qs_f}", method="GET"), timeout=14.0).read().decode("utf-8"))
            elif route == "models/accounts/login/start":
                if self.command != "POST":
                    method_not_allowed("POST")
                    return
                if not self.require_admin():
                    return
                req = Request("http://172.20.0.1:18788/accounts/login/start", data=b"{}", headers={"Content-Type": "application/json"}, method="POST")
                data = json.loads(urlopen(req, timeout=20.0).read().decode("utf-8"))
            elif route == "models/accounts/login/submit":
                if self.command != "POST":
                    method_not_allowed("POST")
                    return
                if not self.require_admin():
                    return
                payload = self.read_json() or {}
                req = Request("http://172.20.0.1:18788/accounts/login/submit", data=json.dumps({"code": str(payload.get("code") or "")}).encode("utf-8"), headers={"Content-Type": "application/json"}, method="POST")
                data = json.loads(urlopen(req, timeout=20.0).read().decode("utf-8"))
            elif route == "models/accounts/select":
                if self.command != "POST":
                    method_not_allowed("POST")
                    return
                if not self.require_admin():
                    return
                payload = self.read_json() or {}
                req = Request("http://172.20.0.1:18788/accounts/select", data=json.dumps({"id": str(payload.get("id") or "")}).encode("utf-8"), headers={"Content-Type": "application/json"}, method="POST")
                data = json.loads(urlopen(req, timeout=6.0).read().decode("utf-8"))
            elif route == "models/images":
                data = _collect_image_providers_quota()
            elif route == "models/images/test":
                if self.command != "POST":
                    method_not_allowed("POST")
                    return
                if not self.require_admin():
                    return
                payload = self.read_json() or {}
                data = _test_image_provider(str(payload.get("provider") or ""))
            elif route == "models/images/select":
                if self.command != "POST":
                    method_not_allowed("POST")
                    return
                if not self.require_admin():
                    return
                payload = self.read_json() or {}
                prov = str(payload.get("provider") or "").strip()
                role = str(payload.get("role") or "current").strip()
                if not prov:
                    self.send_error_json(HTTPStatus.BAD_REQUEST, "缺少生图通道名称")
                    return
                # /runtime 只读挂载：选择结果写 /data，fmbot 生图时读取
                if role == "fallback":
                    Path("/data/image-fallback-selection").write_text(prov + "\n", encoding="utf-8")
                else:
                    Path("/data/image-model-selection").write_text(prov + "\n", encoding="utf-8")
                _IMG_CACHE["ts"] = 0.0
                record_audit("select", f"image_model:{role}", prov, actor)
                data = {"ok": True, "provider": prov, "role": role}
            elif route == "models/images/save":
                if self.command != "POST":
                    method_not_allowed("POST")
                    return
                if not self.require_admin():
                    return
                payload = self.read_json() or {}
                prov = str(payload.get("provider") or "").strip()
                model_id = str(payload.get("model") or "").strip()
                base_url = str(payload.get("base_url") or "").strip()
                api_key = str(payload.get("api_key") or "").strip()
                can_gen = bool(payload.get("can_generate", True))
                can_edit = bool(payload.get("can_edit", True))
                timeout_s = max(15, min(600, int(payload.get("timeout") or 180)))
                if not prov or not model_id or not base_url:
                    self.send_error_json(HTTPStatus.BAD_REQUEST, "通道名称、模型 ID 和 API 地址不能为空")
                    return
                # /runtime 只读：通道配置覆盖存 /data，读取时合并
                _ovp = Path("/data/image-providers-override.json")
                try:
                    _ov = json.loads(_ovp.read_text(encoding="utf-8")) if _ovp.exists() else {}
                except Exception:
                    _ov = {}
                if not isinstance(_ov, dict):
                    _ov = {}
                _old = _ov.get(prov) if isinstance(_ov.get(prov), dict) else {}
                _final_key = api_key or str(_old.get("api_key") or "")
                if not _final_key:
                    # 沿用 config.toml 里的原 key（只读读取）
                    try:
                        import tomllib as _tomllib2
                        _parsed2 = _tomllib2.loads(Path("/runtime/config.toml").read_text(encoding="utf-8", errors="ignore"))
                        _final_key = str((((_parsed2.get("llm") or {}).get("image_provider") or {}).get(prov) or {}).get("api_key") or "")
                    except Exception:
                        _final_key = ""
                _ov[prov] = {"base_url": base_url, "api_key": _final_key, "model": model_id,
                             "can_generate": can_gen, "can_edit": can_edit, "timeout": timeout_s}
                _ovp.write_text(json.dumps(_ov, ensure_ascii=False, indent=2), encoding="utf-8")
                try:
                    _ovp.chmod(0o600)
                except Exception:
                    pass
                _IMG_CACHE["ts"] = 0.0
                record_audit("save", "image_model", prov, actor)
                data = {"ok": True, "provider": prov}
            elif route == "qq/screen":
                if self.command != "GET":
                    method_not_allowed("GET")
                    return
                # 直接返回 PNG（不走 {"ok":true,"data":...} 包装）：
                # 60s 内复用现有图；?force=1 或过期则触发宿主机代理抓图。
                png, meta = v4.qq_screen_png(arg("force"))
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "image/png")
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-QQ-Screen-Mtime", str(int(meta.get("mtime") or 0)))
                self.send_header("X-QQ-Screen-Mtime-Text", str(meta.get("mtime_text") or ""))
                self.send_header("X-QQ-Screen-Bytes", str(meta.get("bytes") or len(png)))
                self.send_header("X-QQ-Screen-Md5", str(meta.get("md5") or ""))
                self.send_header("X-QQ-Screen-Fresh", "1" if meta.get("fresh") else "0")
                self.send_header("X-QQ-Screen-Stale", "1" if meta.get("stale") else "0")
                self.send_header("X-QQ-Screen-Triggered", "1" if meta.get("triggered") else "0")
                self.send_header("Content-Length", str(len(png)))
                self.end_headers()
                try:
                    self.wfile.write(png)
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
                return
            elif route == "qq/refresh":
                if self.command != "POST":
                    method_not_allowed("POST")
                    return
                data = v4.qq_refresh()
                record_audit("refresh", "qq.screen", str(data.get("mtime_text") or ""), actor)
            elif route == "qq/restart":
                if self.command != "POST":
                    method_not_allowed("POST")
                    return
                payload = self.read_json()
                if not isinstance(payload, dict):
                    raise v2.ApiError("请求体必须是 JSON 对象")
                data = v4.qq_restart(payload.get("target"), payload.get("dry_run"),
                                     payload.get("confirm"))
                record_audit("restart", "qq",
                             "%s%s" % (payload.get("target") or "-",
                                       ":dry-run" if data.get("dry_run") else ""), actor)
            elif route == "notify/read":
                # 通知已读指纹服务端持久化：GET 读（已登录），POST 写（上方已 require_admin）
                if self.command == "GET":
                    data = {"ok": True, "read": notify_read_load()}
                elif self.command == "POST":
                    payload = self.read_json()
                    if not isinstance(payload, dict) or not isinstance(payload.get("read"), dict):
                        raise v2.ApiError("请求体必须是 {read: {key: fingerprint}}")
                    data = {"ok": True, "read": notify_read_save(payload["read"])}
                else:
                    method_not_allowed("GET, POST")
                    return
            elif route == "config/hot":
                if self.command == "POST":
                    payload = self.read_json()
                    if not isinstance(payload, dict):
                        raise v2.ApiError("请求体必须是 JSON 对象")
                    patch = {k: payload[k] for k in ("reply_prefix", "trigger_sensitivity", "reply_timeout_sec", "log_level") if k in payload}
                    data = _fmbot_req("POST", "/v1/hot-config", patch, 8.0)
                    if "nightly_enabled" in payload:
                        on = bool(payload["nightly_enabled"])
                        sw = {k: on for k in ("memory", "compress", "diagnose", "qc", "code_review", "image_tag", "scout_audit", "daily_copy", "search_compress")}
                        sw["typing_gen"] = False
                        v2.apifuli_nightly_update({"switches": sw})
                    if isinstance(payload.get("quota_alert"), dict):
                        try:
                            quota_alert_save(payload["quota_alert"])
                        except ValueError as exc:
                            raise v2.ApiError(str(exc))
                    record_audit("set", "hot-config", ",".join(sorted(payload.keys())), actor)
                    data = {"ok": True, "config": (data or {}).get("config") or {},
                            "quota_alert": quota_alert_config(),
                            "nightly_enabled": any(v for k, v in v2.apifuli_nightly_status().get("switches", {}).items() if k != "typing_gen")}
                elif self.command == "GET":
                    fb = _fmbot_req("GET", "/v1/hot-config", None, 8.0)
                    data = {"ok": True, "config": (fb or {}).get("config") or {},
                            "quota_alert": quota_alert_config(),
                            "nightly_enabled": any(v for k, v in v2.apifuli_nightly_status().get("switches", {}).items() if k != "typing_gen")}
                else:
                    method_not_allowed("GET, POST")
                    return
            # ══ v4.2: 回复前缀开关（/runtime/reply-prefix.txt）══════════════
            elif route == "prefix":
                if self.command == "POST":
                    payload = self.read_json()
                    if not isinstance(payload, dict):
                        raise v2.ApiError("请求体必须是 JSON 对象")
                    data = v4.prefix_write(payload.get("action"), payload.get("text"))
                    record_audit("set", "reply-prefix",
                                 "%s:%s" % (data.get("action"), data.get("prefix")), actor)
                elif self.command == "GET":
                    data = v4.prefix_state()
                else:
                    method_not_allowed("GET, POST")
                    return
            elif route == "prefix/apply":
                if self.command != "POST":
                    method_not_allowed("POST")
                    return
                payload = self.read_json()
                if not isinstance(payload, dict):
                    payload = {}
                data = v4.prefix_apply(payload.get("dry_run"))
                record_audit("apply", "reply-prefix",
                             "restart-bot" + (":dry-run" if data.get("dry_run") else ""), actor)
            # ══ v4: D. 健康历史 / 缓存状态 ═════════════════════════════════
            elif route == "health/history":
                data = v4.health_history(arg("days", "7"))
            elif route == "cache/stats":
                data = v4.cache_stats(rate_limit_config())
            elif route == "sync/status":
                data = v5.sync_status(_fmbot_req, fetch_domain,
                    float(_ONEBOT_GROUPS_CACHE.get("ts") or 0), float(_ONEBOT_FRIENDS_CACHE.get("ts") or 0))
            elif route == "sync/reconcile":
                if self.command != "POST":
                    method_not_allowed("POST"); return
                if not self.require_admin():
                    return
                payload = self.read_json() or {}
                data = _fmbot_req("POST", "/v1/sync/reconcile", payload if isinstance(payload, dict) else {}, 30.0)
                # refresh admin onebot caches too
                try:
                    _onebot_group_map(force=True); _onebot_friend_map(force=True)
                except Exception:
                    pass
                record_audit("reconcile", "sync", "simulate" if (payload or {}).get("simulate") else "real", actor)
            elif route == "social/events":
                _soc_q = {"limit": max(1, min(200, _int_arg(arg("limit", "100"), 100)))}
                if arg("status"):
                    _soc_q["status"] = arg("status")
                data = _fmbot_req("GET", "/v1/social?" + urlencode(_soc_q), None, 6.0)
            elif route in ("social/decide", "social/simulate"):
                if self.command != "POST":
                    method_not_allowed("POST"); return
                if not self.require_admin():
                    return
                payload = self.read_json() or {}
                if not isinstance(payload, dict):
                    raise v2.ApiError("请求体必须是 JSON 对象")
                data = _fmbot_req("POST", "/v1/" + route, {**payload, "actor": actor}, 20.0)
                if isinstance(data, dict) and data.get("ok") is False:
                    raise v2.ApiError(str(data.get("error") or "社交事件处理失败"), 502)
                record_audit(route.replace("/", "_"), "social", str(payload.get("id") or payload.get("kind") or ""), actor)
            elif route == "reports/digest":
                if self.command != "POST":
                    method_not_allowed("POST"); return
                if not self.require_admin():
                    return
                payload = self.read_json() or {}
                if not isinstance(payload, dict):
                    raise v2.ApiError("请求体必须是 JSON 对象")
                _date = str(payload.get("date") or "").strip()
                if _date:
                    try:
                        _d = datetime.strptime(_date, "%Y-%m-%d").date()
                    except ValueError:
                        raise v2.ApiError("日期格式应为 YYYY-MM-DD", 400)
                    if _d > datetime.now().date():
                        raise v2.ApiError("不能生成未来日期的日报", 400)
                _res = _fmbot_req("POST", "/v1/plugins/group-daily/generate", payload, 60.0)
                _err = str((_res or {}).get("error") or "") if isinstance(_res, dict) else ""
                if isinstance(_res, dict) and _res.get("ok") is False and (
                        "not loaded" in _err or "unreachable" in _err):
                    # fmbot/插件不可用时走 fm-domain 旧生成路径兜底，日报页不坏
                    data = proxy_domain_post("/reports/daily/digest", payload, timeout=60)
                elif isinstance(_res, dict) and _res.get("ok") is False:
                    raise v2.ApiError(_err or "日报提炼失败", 502)
                else:
                    # 与旧 proxy_domain_post 同形 {ok, data:{...}}，前端不变
                    data = {"ok": True, "data": _res}
                if isinstance(data, dict) and data.get("ok") is False:
                    raise v2.ApiError(str(data.get("error") or "日报提炼失败"), 502)
                record_audit("digest", "reports", _date or "today", actor)
            elif route.startswith("shell/"):
                # 全局壳（C组）：shell/audit 留痕、shell/audit/undo-plan、shell/badges 角标。
                _payload = self.read_json() if self.command == "POST" else None
                try:
                    data = v5.handle_shell_route(
                        route, self.command, query, _payload,
                        {"audit_items": lambda: filtered_audit(query),
                         "sync_status": lambda: v5.sync_status(
                             _fmbot_req, fetch_domain,
                             float(_ONEBOT_GROUPS_CACHE.get("ts") or 0),
                             float(_ONEBOT_FRIENDS_CACHE.get("ts") or 0))})
                except ValueError as exc:
                    raise v2.ApiError(str(exc), 404)
            elif route == "behavior" or route.startswith("behavior/"):
                # FM 行为管理（每群风格/触发词、敏感词/黑名单、定时消息、存图图库）：
                # 业务在 fmbot behavior_admin.py，经 api_behavior 转发；POST 已由上方统一闸门要求管理员。
                import api_behavior as _beh
                _payload = self.read_json() if self.command == "POST" else None
                data = _beh.dispatch(_fmbot_req, self.command,
                                     route.removeprefix("behavior").strip("/"),
                                     _payload, {"group_id": arg("group_id")}, v2.ApiError)
                if self.command == "POST":
                    record_audit("set", "behavior", route, actor)
            else:
                self.send_error_json(HTTPStatus.NOT_FOUND, "未知的 v2 接口")
                return
        except _BodyTooLarge:
            raise
        except v2.ApiError as exc:
            record_error("v2", exc.message, actor, request.path)
            # 5xx 的 message 可能带上游原文/路径/连接串，对外只给人话，细节进错误记录。
            if int(exc.status or 500) >= 500:
                self.send_error_json(exc.status, "服务暂时不可用，请稍后重试。")
            else:
                self.send_error_json(exc.status, exc.message)
            return
        except Exception as exc:  # noqa: BLE001
            record_error("v2", f"v2 接口失败：{type(exc).__name__}: {exc}", actor, request.path)
            self.send_error_json(HTTPStatus.INTERNAL_SERVER_ERROR, "服务内部错误，请稍后重试。")
            return
        self.send_json(HTTPStatus.OK, {"ok": True, "data": data})

    # ══ v3 扩展：SSE 日志流 / CSV 导出流 / 自检矩阵 ══════════════════════════

    def _sse_send(self, event: str, payload: dict) -> None:
        """发一个 SSE data 帧。

        兼容性考虑：用「默认 message 事件」而不是命名事件（event: xxx），
        这样前端用 es.onmessage 也能直接收到；事件类型放在 data.type 里，
        需要区分的实现可以用 addEventListener('message') + 判断 type。
        """
        body = {"type": event}
        body.update(payload or {})
        data = json.dumps(body, ensure_ascii=False)
        frame = ("data: %s\n\n" % data).encode("utf-8")
        self.wfile.write(frame)
        self.wfile.flush()

    def _sse_comment(self, text: str) -> None:
        """SSE 注释行（keepalive），浏览器不会当消息派发。"""
        self.wfile.write((": %s\n\n" % str(text).replace("\n", " ")).encode("utf-8"))
        self.wfile.flush()

    def handle_logs_stream(self, tail: str = "100", since: str = "", seconds: str = "180") -> None:
        """GET /api/v2/logs/stream：真正的 text/event-stream。

        后台容器没有 docker socket，所以 SSE 的数据源是宿主机 ops-agent 的
        `docker logs fm-cosmobot --timestamps --since <上一次时间戳>`；每轮把新行
        以 event: log 推给前端，附带 ping 心跳。客户端断开（BrokenPipe）即退出。
        """
        import api_v2 as v2
        try:
            tail_n = max(1, min(500, int(tail or 100)))
        except (TypeError, ValueError):
            tail_n = 100
        try:
            duration = max(5, min(300, int(seconds or 180)))
        except (TypeError, ValueError):
            duration = 180
        cursor = str(since or "").strip()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Connection", "close")
        self.end_headers()
        deadline = time.time() + duration
        first = True
        last_key: tuple[str, str] | None = None
        try:
            self._sse_send("hello", {"source": "host-ops-agent:docker logs",
                                     "container": "fm-cosmobot", "tail": tail_n,
                                     "duration_seconds": duration, "at": int(time.time())})
            while time.time() < deadline:
                try:
                    payload = v2.ops_logs(tail=tail_n if first else 500,
                                          since="" if first else cursor)
                    lines = payload.get("lines") or []
                except v2.ApiError as exc:
                    self._sse_send("error", {"message": exc.message, "status": exc.status})
                    break
                sent = 0
                for line in lines:
                    line_ts = str(line.get("ts") or "")
                    key = (line_ts, str(line.get("text") or ""))
                    # --since 是包含式边界：跳过上一批已经推过的最后一行
                    if not first and key == last_key:
                        continue
                    last_key = key
                    self._sse_send("log", {"ts": line_ts,
                                           "text": str(line.get("text") or "")[:4000],
                                           "stream": line.get("stream") or ""})
                    sent += 1
                    if line_ts:
                        cursor = line_ts
                self._sse_send("ping", {"at": int(time.time()), "sent": sent,
                                        "cursor": cursor, "remaining_seconds": int(deadline - time.time())})
                self._sse_comment("keepalive at=%d" % int(time.time()))
                first = False
                time.sleep(2.0 if sent else 3.0)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            try:
                self._sse_send("end", {"reason": "duration-timeout"})
            except Exception:  # noqa: BLE001  客户端已断开时忽略
                pass
            self.close_connection = True

    def stream_csv(self, chunks, filename: str) -> None:
        """把 CSV 生成器流式写给浏览器（不缓冲、无 Content-Length，Connection: close）。"""
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/csv; charset=utf-8")
        self.send_header("Content-Disposition", 'attachment; filename="%s"' % filename)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        try:
            for chunk in chunks:
                if chunk:
                    self.wfile.write(chunk.encode("utf-8"))
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    # ══ 自检：并发 HTTP 探针 + 安全回归断言（QA P1-3 / P0-1 / P1-1）══════════
    def _http_probe(self, port: int, path: str, cookie: str, method: str = "GET",
                    body: bytes | None = None, timeout: float = 25.0) -> tuple[int | None, bytes, str]:
        """发一个内部 HTTP 探针（带 X-FM-Selftest: 1 免限流），返回 (status, body, error)。"""
        headers = {"Cookie": cookie, "Accept": "application/json",
                   "X-FM-Selftest": "1", "User-Agent": "fm-admin-selftest/1.1"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        request = Request("http://127.0.0.1:%d%s" % (port, path), data=body,
                          headers=headers, method=method)
        status: int | None = None
        payload = b""
        error_text = ""
        try:
            with urlopen(request, timeout=timeout) as response:
                status = int(response.status)
                # memory/tree、镜像列表等响应几十 KB，必须读全，否则 JSON 截断会误报
                payload = response.read(4 * 1024 * 1024)
        except HTTPError as error:
            status = int(error.code)
            try:
                payload = error.read(8000)
            except Exception:  # noqa: BLE001
                payload = b""
        except Exception as error:  # noqa: BLE001
            error_text = "%s: %s" % (type(error).__name__, str(error)[:300])
        return status, payload, error_text

    def _probe_check(self, port: int, cookie: str, name: str, path: str,
                     required: bool = True, method: str = "GET",
                     body: bytes | None = None, expect: str = "json") -> dict:
        """跑一个探针并组装标准 check 结构。expect="png" 时校验 PNG magic（QQ 截图接口）。"""
        started = time.monotonic()
        status, payload, error_text = self._http_probe(port, path, cookie, method=method, body=body)
        elapsed = round((time.monotonic() - started) * 1000, 1)
        ok = bool(status and 200 <= status < 300)
        parsed: object = None
        if ok and expect == "png":
            if not payload or not payload.startswith(b"\x89PNG\r\n\x1a\n"):
                ok = False
                error_text = "响应不是 PNG（%d 字节）" % len(payload)
        elif ok and payload:
            try:
                parsed = json.loads(payload.decode("utf-8", "replace"))
            except (ValueError, UnicodeDecodeError):
                ok = False
                error_text = "响应不是 JSON"
            if isinstance(parsed, dict) and parsed.get("ok") is False:
                ok = False
                error_text = str(parsed.get("error") or "ok=false")
        elif ok and not payload:
            ok = False
            error_text = "响应为空"
        return {
            "name": name,
            "kind": "http",
            "method": method,
            "path": path,
            "http_status": status,
            "ms": elapsed,
            "ok": ok,
            "level": "ok" if ok else ("fail" if required else "warn"),
            "required": bool(required),
            "error": error_text,
        }

    def _selftest_http_checks(self) -> list[dict]:
        """以当前 cookie 并发探测本机接口（QA P1-3：串行 53s → 并发目标 <35s）。

        - 探针带 X-FM-Selftest: 1 头 → 免限流计数；
        - 宿主机代理类接口（/api/v2/ops/*）统一加 `wait=0`：缓存优先、首次不等
          （返回 warming），避免单个 ops 探针把整体拖到 20~30s。
        """
        port = int(getattr(self.server, "server_address", ("", 8090))[1] or 8090)
        cookie = str(self.headers.get("Cookie") or "")
        checks: list[dict] = []
        probes: list[dict] = []
        for name, path, required in SELFTEST_HTTP_ROUTES:
            expect = "png" if path.startswith("/api/v2/qq/screen") else "json"
            probes.append({"name": name, "path": path, "required": required, "expect": expect})
        # 文库正文要动态取一个真实 id 才能探（id 是哈希，别硬编码；命中缓存，几乎不花时间）
        try:
            import api_v4 as v4
            library = v4.library_list(fetch_domain, 1, 0)
            items = library.get("items") or []
            text_id = str((items[0] or {}).get("id") or "") if items else ""
        except Exception:  # noqa: BLE001
            text_id = ""
        if text_id:
            probes.append({"name": "v4:library/text", "path": "/api/v2/library/text?id=" + text_id,
                           "required": True})
        else:
            checks.append({
                "name": "v4:library/text", "kind": "http", "method": "GET", "path": "",
                "http_status": None, "ms": 0.0, "ok": False, "level": "warn",
                "required": False, "error": "拿不到文库 id，跳过正文探针（/library/list 无数据）",
            })
        for item in probes:
            if item["path"].startswith("/api/v2/ops/"):
                item["path"] += ("&" if "?" in item["path"] else "?") + "wait=0"
        workers = max(4, min(10, len(probes)))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(self._probe_check, port, cookie, item["name"],
                                   item["path"], item["required"], "GET", None,
                                   item.get("expect", "json")) for item in probes]
            for future in futures:
                try:
                    checks.append(future.result())
                except Exception as exc:  # noqa: BLE001  单个探针崩溃不影响整体自检
                    checks.append({
                        "name": "probe-error", "kind": "http", "method": "GET", "path": "",
                        "http_status": None, "ms": 0.0, "ok": False, "level": "fail",
                        "required": True, "error": "%s: %s" % (type(exc).__name__, str(exc)[:200]),
                    })
        return checks

    def _selftest_security_checks(self) -> list[dict]:
        """安全回归断言（QA P0-1 / P1-1）：

        1) security:readonly-write-403 —— 临时只读会话 POST/DELETE 所有 v2 写接口必须 403；
        2) security:readonly-config-masked —— 临时只读会话读 /api/v2/config/toml 必须脱敏；
        3) security:admin-config-plain（仅当调用者本身是 admin）—— 管理员读配置应保持可用。
        临时会话用完即删，不写 auth.json、不产生审计副作用。
        """
        port = int(getattr(self.server, "server_address", ("", 8090))[1] or 8090)
        checks: list[dict] = []
        read_only_id = secrets.token_hex(16)
        with LOCK:
            SESSIONS[read_only_id] = {"username": "selftest-readonly", "login_time": time.time(),
                                       "is_admin": False, "token_id": None}
        read_only_cookie = "fm_session=" + read_only_id
        try:
            started = time.monotonic()
            failures: list[dict] = []
            for method, path, body_text in SELFTEST_READONLY_DENY_PROBES:
                body = body_text.encode("utf-8") if method != "GET" else None
                status, payload, error_text = self._http_probe(port, path, read_only_cookie,
                                                               method=method, body=body, timeout=20.0)
                if status != 403:
                    failures.append({"method": method, "path": path, "http_status": status,
                                     "error": error_text,
                                     "body": payload[:200].decode("utf-8", "replace")})
            checks.append({
                "name": "security:readonly-write-403",
                "kind": "security", "method": "PROBE", "path": "POST/DELETE /api/v2/*(写)",
                "http_status": 403 if not failures else None,
                "ms": round((time.monotonic() - started) * 1000, 1),
                "ok": not failures, "level": "ok" if not failures else "fail",
                "required": True, "error": "" if not failures else "%d 个写接口未返回 403" % len(failures),
                "detail": {"probes": len(SELFTEST_READONLY_DENY_PROBES), "failures": failures[:6]},
            })

            started = time.monotonic()
            status, payload, error_text = self._http_probe(
                port, "/api/v2/config/toml?days=0", read_only_cookie, timeout=20.0)
            masked = False
            leaked: list[str] = []
            detail: object = None
            if status == 200:
                try:
                    data = (json.loads(payload.decode("utf-8", "replace")).get("data") or {})
                    content = str(data.get("content") or "")
                    masked = bool(data.get("masked")) or "***masked***" in content
                    leaked = re.findall(r"(sk-[A-Za-z0-9_\-]{16,}|Ogn_[A-Za-z0-9_\-]{16,})", content)
                    detail = {"masked": bool(data.get("masked")),
                              "content_chars": len(content),
                              "sha256": str(data.get("sha256") or "")[:16]}
                except (ValueError, UnicodeDecodeError) as exc:
                    error_text = error_text or str(exc)[:200]
            ok = status == 200 and masked and not leaked
            checks.append({
                "name": "security:readonly-config-masked",
                "kind": "security", "method": "GET", "path": "/api/v2/config/toml",
                "http_status": status,
                "ms": round((time.monotonic() - started) * 1000, 1),
                "ok": ok, "level": "ok" if ok else "fail", "required": True,
                "error": "" if ok else ("HTTP %s / masked=%s / 明文命中=%s / %s"
                                        % (status, masked, len(leaked), error_text[:160])),
                "detail": detail,
            })

            # QQ 登录面板：            # 回复前缀：只读 token POST /api/v2/prefix 必须 403
            started = time.monotonic()
            status, payload, error_text = self._http_probe(
                port, "/api/v2/prefix", read_only_cookie, method="POST",
                body=b'{"action":"off"}', timeout=20.0)
            ok = status == 403
            checks.append({
                "name": "security:prefix-readonly-403",
                "kind": "security", "method": "POST", "path": "/api/v2/prefix",
                "http_status": status,
                "ms": round((time.monotonic() - started) * 1000, 1),
                "ok": ok, "level": "ok" if ok else "fail", "required": True,
                "error": "" if ok else ("只读 token 写前缀未返回 403（HTTP %s / %s）"
                                        % (status, payload[:160].decode("utf-8", "replace"))),
                "detail": {"expected": 403, "actual": status},
            })

            # 回复前缀：非法 action 必须 400 且不写文件（临时管理员会话；非法动作无副作用）
            prefix_admin_id = secrets.token_hex(16)
            with LOCK:
                SESSIONS[prefix_admin_id] = {"username": "selftest-prefix-admin",
                                             "login_time": time.time(), "is_admin": True,
                                             "token_id": None}
            before_sha = after_sha = None
            status2 = None
            payload2 = b""
            error_text2 = ""
            try:
                import api_v4 as prefix_v4
                before_sha = (prefix_v4.prefix_state() or {}).get("file_sha256")
                status2, payload2, error_text2 = self._http_probe(
                    port, "/api/v2/prefix", "fm_session=" + prefix_admin_id, method="POST",
                    body=b'{"action":"selftest-invalid-action"}', timeout=20.0)
                after_sha = (prefix_v4.prefix_state() or {}).get("file_sha256")
            finally:
                with LOCK:
                    SESSIONS.pop(prefix_admin_id, None)
            parsed_ok = False
            message = error_text2
            try:
                parsed2 = json.loads(payload2.decode("utf-8", "replace"))
                message = str(parsed2.get("error") or "")
                parsed_ok = parsed2.get("ok") is False and "action" in message
            except (ValueError, UnicodeDecodeError):
                parsed_ok = False
            ok2 = status2 == 400 and parsed_ok and before_sha == after_sha
            checks.append({
                "name": "v4:prefix-invalid-action-400",
                "kind": "security", "method": "POST", "path": "/api/v2/prefix",
                "http_status": status2,
                "ms": 0.0,
                "ok": ok2, "level": "ok" if ok2 else "fail", "required": True,
                "error": "" if ok2 else ("非法 action 未返回 400 或写了文件：status=%s sha_same=%s %s"
                                        % (status2, before_sha == after_sha, message[:160])),
                "detail": {"expected": 400, "actual": status2,
                           "file_sha_unchanged": before_sha == after_sha,
                           "error_preview": message[:200]},
            })

            # 只读 token POST /api/v2/qq/restart 必须 403（重启属高危写操作）
            started = time.monotonic()
            status, payload, error_text = self._http_probe(
                port, "/api/v2/qq/restart", read_only_cookie, method="POST",
                body=b'{"target":"bot","dry_run":true}', timeout=20.0)
            ok = status == 403
            checks.append({
                "name": "security:qq-restart-readonly-403",
                "kind": "security", "method": "POST", "path": "/api/v2/qq/restart",
                "http_status": status,
                "ms": round((time.monotonic() - started) * 1000, 1),
                "ok": ok, "level": "ok" if ok else "fail", "required": True,
                "error": "" if ok else ("只读 token 重启接口未返回 403（HTTP %s / %s）"
                                        % (status, payload[:160].decode("utf-8", "replace"))),
                "detail": {"expected": 403, "actual": status},
            })

            # QA P2-2：未登录访问 /login.html 必须拿到登录页（以前落到 require_auth 返回 401 JSON）
            started = time.monotonic()
            status, payload, error_text = self._http_probe(port, "/login.html", "", timeout=15.0)
            ok = status == 200 and b"<html" in payload[:4096].lower()
            checks.append({
                "name": "security:login-page-public",
                "kind": "security", "method": "GET", "path": "/login.html（未登录）",
                "http_status": status,
                "ms": round((time.monotonic() - started) * 1000, 1),
                "ok": ok, "level": "ok" if ok else "warn", "required": False,
                "error": "" if ok else ("未登录访问 /login.html 返回 HTTP %s / %s"
                                        % (status, error_text[:120])),
                "detail": {"bytes": len(payload)},
            })
        finally:
            with LOCK:
                SESSIONS.pop(read_only_id, None)
        return checks

    def handle_selftest(self) -> None:
        """GET /api/v2/selftest：内部资源项 + 并发 HTTP 探针 + 安全断言。

        QA P1-3：HTTP 探针并发（10 线程）而不是串行；宿主机代理类探针带 wait=0 不阻塞。
        """
        import api_v2 as v2
        import api_v4 as v4
        started = time.monotonic()
        internal: list[dict] = []
        harness_error = ""
        try:
            internal = v2.selftest_internal(fetch_domain, fetch_rpc)
        except Exception as exc:  # noqa: BLE001  自检本身绝不能 500
            harness_error = "%s: %s" % (type(exc).__name__, str(exc)[:300])
        try:
            internal = internal + v4.selftest_v4_checks()
        except Exception as exc:  # noqa: BLE001
            harness_error = (harness_error + "; " if harness_error else "") + \
                "v4 checks: %s: %s" % (type(exc).__name__, str(exc)[:200])
        # HTTP 探针与安全断言互不依赖，并行跑（省掉一半串行时间）
        http_checks: list[dict] = []
        security_checks: list[dict] = []
        with ThreadPoolExecutor(max_workers=2) as pool:
            http_future = pool.submit(self._selftest_http_checks)
            security_future = pool.submit(self._selftest_security_checks)
            try:
                http_checks = http_future.result()
            except Exception as exc:  # noqa: BLE001
                harness_error = (harness_error + "; " if harness_error else "") + \
                    "http probes: %s: %s" % (type(exc).__name__, str(exc)[:200])
            try:
                security_checks = security_future.result()
            except Exception as exc:  # noqa: BLE001
                harness_error = (harness_error + "; " if harness_error else "") + \
                    "security probes: %s: %s" % (type(exc).__name__, str(exc)[:200])
        # QA P2-5：只读令牌访问 sessions/tokens 的 403 属预期，标记出来让前端标黄而不是标红
        for item in http_checks:
            if item.get("name") in ("v2:sessions", "v2:tokens") and item.get("http_status") == 403:
                item["expected_denied"] = True
                item["error"] = "预期内：只读令牌无管理员权限（403）"
        checks = internal + security_checks + http_checks
        required_failed = [item for item in checks if item.get("required") and not item.get("ok")]
        optional_failed = [item for item in checks if not item.get("required") and not item.get("ok")]
        expected_denied = [item for item in checks if item.get("expected_denied")]
        passed = [item for item in checks if item.get("ok")]
        warn_names = [item.get("name") for item in checks if item.get("level") == "warn"]
        summary = {
            "total": len(checks),
            "passed": len(passed),
            "failed": len(required_failed) + len(optional_failed),
            "failed_required": len(required_failed),
            "failed_optional": len(optional_failed),
            "failed_optional_unexpected": len([item for item in optional_failed
                                               if not item.get("expected_denied")]),
            "expected_denied": len(expected_denied),
            "expected_denied_names": [item.get("name") for item in expected_denied],
            "levels": {
                "ok": sum(1 for item in checks if item.get("level") == "ok"),
                "warn": sum(1 for item in checks if item.get("level") == "warn"),
                "fail": sum(1 for item in checks if item.get("level") == "fail"),
            },
            "wall_ms": round((time.monotonic() - started) * 1000, 1),
            "failed_names": [item.get("name") for item in required_failed],
            "optional_failed_names": [item.get("name") for item in optional_failed],
            "warn_names": warn_names,
            "parallel_http_probes": True,
            "security_checks": len(security_checks),
        }
        self.send_json(HTTPStatus.OK, {"ok": True, "data": {
            "ok": not required_failed,
            "checked_at": time.time(),
            "checked_at_text": time.strftime("%Y-%m-%d %H:%M:%S"),
            "base_url": "http://127.0.0.1:%d" % int(getattr(self.server, "server_address", ("", 8090))[1] or 8090),
            "checks": checks,
            "summary": summary,
            "harness_error": harness_error,
            "write_endpoints": SELFTEST_WRITE_ENDPOINTS,
            "note": "HTTP 探针并发执行；/api/v2/ops/* 探针带 wait=0（缓存优先、首次不阻塞宿主代理）；"
                    "安全断言 security:readonly-* 用临时只读会话验证 403/脱敏，不产生副作用。",
        }})

    def _do_POST(self) -> None:
        request = urlparse(self.path)
        if request.path.startswith("/api/v2/"):
            if not self.require_auth():
                return
            self.handle_api_v2(request)
            return
        if request.path == "/api/login":
            self.handle_login()
            return
        if request.path == "/api/logout":
            session = self.current_session()
            if session:
                with LOCK:
                    SESSIONS.pop(session["session_id"], None)
                    _save_sessions()
            body = json.dumps({"ok": True}, ensure_ascii=False).encode("utf-8")
            self.send_response(HTTPStatus.OK)
            self.send_header("Set-Cookie", "fm_session=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0")
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if request.path == "/api/auth/tokens":
            if not self.require_admin():
                return
            self.handle_token_create()
            return
        if request.path == "/api/auth/password":
            if not self.require_admin():
                return
            self.handle_password_change()
            return
        if request.path == "/api/rpc":
            if not self.require_admin():
                return
            self.handle_rpc_proxy()
            return
        if not self.require_admin():
            return
        if request.path == "/api/send-message":
            payload = self.read_json()
            if not isinstance(payload, dict):
                self.send_error_json(HTTPStatus.BAD_REQUEST, "请求体必须是 JSON 对象。")
                return
            required = ["target_type", "target_id", "content"]
            if any(not str(payload.get(key, "")).strip() for key in required):
                self.send_error_json(HTTPStatus.BAD_REQUEST, "target_type、target_id 和 content 不能为空。")
                return
            rpc_payload = {
                "platform": str(payload.get("platform", "qq")),
                "target_type": str(payload["target_type"]),
                "target_id": str(payload["target_id"]),
                "content": str(payload["content"]),
                "media": [str(x) for x in payload.get("media", []) if str(x).strip()],
            }
            result = fetch_rpc("send_direct_message", rpc_payload)
            if result["ok"]:
                record_audit("send", "message", f'{rpc_payload["target_type"]}:{rpc_payload["target_id"]}', "admin")
                self.send_json(HTTPStatus.OK, result)
            else:
                self.send_json(HTTPStatus.BAD_GATEWAY, result)
            return
        if request.path == "/api/models/test":
            payload = self.read_json()
            result = test_model_connection(payload if isinstance(payload, dict) else {})
            self.send_json(HTTPStatus.OK if result["ok"] else HTTPStatus.BAD_REQUEST, result)
            return
        if request.path == "/api/models/compare":
            payload = self.read_json()
            result = compare_models(payload if isinstance(payload, dict) else {})
            self.send_json(HTTPStatus.OK if result["ok"] else HTTPStatus.BAD_REQUEST, result)
            return
        if request.path == "/api/persona/test":
            payload = self.read_json()
            result = test_persona(payload if isinstance(payload, dict) else {})
            self.send_json(HTTPStatus.OK if result["ok"] else HTTPStatus.BAD_REQUEST, result)
            return
        if request.path.startswith("/api/system/restart/"):
            service = request.path.removeprefix("/api/system/restart/").strip("/")
            allowed = {"admin": "fm-admin", "domain": "fm-domain", "cosmobot": "fm-cosmobot"}
            if service not in allowed:
                self.send_error_json(HTTPStatus.BAD_REQUEST, "不支持的服务名称。")
                return
            try:
                subprocess.run(["docker", "restart", allowed[service]], check=True, timeout=30, capture_output=True)
                self.send_json(HTTPStatus.OK, {"ok": True, "service": service})
            except Exception as error:
                self.send_error_json(HTTPStatus.BAD_GATEWAY, sanitize_error(error))
            return
        if request.path in {"/api/domain/group-state", "/api/domain/group-capability", "/api/domain/repeat-follow"}:
            payload = self.read_json()
            if not isinstance(payload, dict):
                self.send_error_json(HTTPStatus.BAD_REQUEST, "请求体必须是 JSON 对象。")
                return
            domain_path = {"/api/domain/group-state": "/group-state", "/api/domain/group-capability": "/group-capability", "/api/domain/repeat-follow": "/repeat-follow/state"}[request.path]
            result = proxy_domain_post(domain_path, payload)
            self.send_json(HTTPStatus.OK if result["ok"] else HTTPStatus.SERVICE_UNAVAILABLE, result)
            return
        if request.path.startswith("/api/runtime/config/"):
            kind = request.path.removeprefix("/api/runtime/config/").strip("/")
            if kind == "rollback":
                self.runtime_config_rollback()
            else:
                self.runtime_config_write(kind)
        elif request.path.startswith("/api/collections/"):
            self.collection_write(request.path.removeprefix("/api/collections/"), replace=False)
        else:
            self.send_error_json(HTTPStatus.NOT_FOUND, "接口不存在。")

    def _do_PUT(self) -> None:
        request = urlparse(self.path)
        if not self.require_admin():
            return
        if request.path.startswith("/api/runtime/config/"):
            self.runtime_config_write(request.path.removeprefix("/api/runtime/config/"))
        elif request.path.startswith("/api/collections/"):
            self.collection_write(request.path.removeprefix("/api/collections/"), replace=True)
        else:
            self.send_error_json(HTTPStatus.NOT_FOUND, "接口不存在。")

    def runtime_config_write(self, raw_kind: str) -> None:
        kind = raw_kind.strip("/")
        payload = self.read_json()
        if not isinstance(payload, dict):
            self.send_error_json(HTTPStatus.BAD_REQUEST, "运行时配置请求必须是 JSON 对象。")
            return
        before_result = fetch_rpc("config.snapshot")
        result = runtime_config_result(kind, payload)
        if result["ok"] and before_result["ok"]:
            after_result = fetch_rpc("config.snapshot")
            if after_result["ok"]:
                actor = self.headers.get("X-FM-Admin-Actor", "admin").strip()[:80] or "admin"
                version_id = save_config_version(before_result["data"], after_result["data"], kind, payload, actor)
                if version_id:
                    result["version_id"] = version_id
        if not result["ok"]:
            record_error("config_sync", result.get("error", "运行时配置同步失败。"), self.headers.get("X-FM-Admin-Actor", "admin"))
        elif isinstance(result.get("data"), dict) and result["data"].get("applied") is False:
            record_error("config_sync", result["data"].get("reason", "配置保存成功但尚未生效。"), self.headers.get("X-FM-Admin-Actor", "admin"))
        self.send_json(HTTPStatus.OK if result["ok"] else HTTPStatus.BAD_GATEWAY, result)

    def runtime_config_rollback(self) -> None:
        payload = self.read_json()
        version_id = payload.get("version_id") if isinstance(payload, dict) else None
        version = next((item for item in read_state()["config_versions"] if item["id"] == version_id), None)
        if version is None:
            self.send_error_json(HTTPStatus.NOT_FOUND, "配置版本不存在。")
            return
        kind, restore = rollback_payload(version)
        if kind is None:
            self.send_error_json(HTTPStatus.CONFLICT, restore)
            return
        before_result = fetch_rpc("config.snapshot")
        if not before_result["ok"]:
            self.send_json(HTTPStatus.BAD_GATEWAY, before_result)
            return
        result = runtime_config_result(kind, restore)
        if not result["ok"]:
            self.send_json(HTTPStatus.BAD_GATEWAY, result)
            return
        after_result = fetch_rpc("config.snapshot")
        if not after_result["ok"]:
            record_error("config_sync", "回滚已执行，但无法确认当前生效状态。", self.headers.get("X-FM-Admin-Actor", "admin"))
            self.send_json(HTTPStatus.BAD_GATEWAY, {"ok": False, "error": "回滚已执行，但无法确认当前生效状态。"})
            return
        actor = self.headers.get("X-FM-Admin-Actor", "admin").strip()[:80] or "admin"
        rollback_record = {
            "id": f"cfg-{int(time.time() * 1000)}-{secrets.token_hex(3)}",
            "at": time.time(), "actor": actor, "kind": kind, "operation": "rollback",
            "target_version_id": version_id, "request": safe_payload(restore),
            "before": before_result["data"], "after": after_result["data"],
            "changes": config_diff(before_result["data"], after_result["data"]),
        }
        state = read_state()
        state["config_versions"].append(rollback_record)
        state["config_versions"] = state["config_versions"][-VERSION_LIMIT:]
        write_state(state)
        result["version_id"] = rollback_record["id"]
        self.send_json(HTTPStatus.OK, result)

    def collection_write(self, raw_path: str, replace: bool) -> None:
        parts = [part for part in raw_path.split("/") if part]
        if len(parts) != 1 and not (replace and len(parts) == 2):
            self.send_error_json(HTTPStatus.BAD_REQUEST, "新增使用 /api/collections/{resource}，修改使用 /api/collections/{resource}/{id}。")
            return
        collection = parts[0]
        if collection not in COLLECTIONS:
            self.send_error_json(HTTPStatus.NOT_FOUND, "管理资源不存在。")
            return
        item, error = validate_item(self.read_json())
        if error:
            self.send_error_json(HTTPStatus.BAD_REQUEST, error)
            return
        state = read_state()
        target_id = parts[1] if replace else item["id"]
        if replace and target_id not in state[collection]:
            self.send_error_json(HTTPStatus.NOT_FOUND, "记录不存在。")
            return
        if not replace and target_id in state[collection]:
            self.send_error_json(HTTPStatus.CONFLICT, "id 已存在，请使用 PUT 修改。")
            return
        item["id"] = target_id
        state[collection][target_id] = item
        write_state(state)
        actor = self.headers.get("X-FM-Admin-Actor", "admin").strip()[:80] or "admin"
        record_audit("update" if replace else "create", collection, target_id, actor)
        self.send_json(HTTPStatus.OK, {"ok": True, "item": item})

    def _do_DELETE(self) -> None:
        request = urlparse(self.path)
        if request.path.startswith("/api/auth/tokens/"):
            if not self.require_admin():
                return
            self.handle_token_revoke(request.path.removeprefix("/api/auth/tokens/").strip("/"))
            return
        if request.path.startswith("/api/v2/"):
            # v4：DELETE /api/v2/sessions/{id} 踢会话（id 支持脱敏形式；默认不许踢自己）
            if not self.v2_rate_gate():
                return
            if request.path.startswith("/api/v2/sessions"):
                if not self.require_admin():
                    return
                ident = unquote(request.path[len("/api/v2/sessions"):].strip("/"))
                query = parse_qs(request.query)
                allow_self = (query.get("self") or ["0"])[0].lower() in {"1", "true", "yes", "on"}
                try:
                    data = kick_admin_session(ident, self.current_session(), allow_self)
                except ValueError as exc:
                    self.send_error_json(HTTPStatus.BAD_REQUEST, str(exc))
                    return
                if not data.get("matched"):
                    self.send_error_json(HTTPStatus.NOT_FOUND,
                                         "没有匹配的会话：" + str(ident)[:60] +
                                         "（可用 GET /api/v2/sessions 查看 session_id）")
                    return
                actor = (self.headers.get("X-FM-Admin-Actor") or "admin").strip()[:80] or "admin"
                record_audit("kick", "sessions", "count=%d" % int(data.get("count") or 0), actor)
                self.send_json(HTTPStatus.OK, {"ok": True, "data": data})
                return
            self.send_error_json(HTTPStatus.NOT_FOUND, "未知的 v2 DELETE 接口。")
            return
        if not self.require_admin():
            return
        if request.path.startswith("/api/runtime/config/"):
            kind = request.path.removeprefix("/api/runtime/config/").strip("/")
            result = runtime_config_result(kind, {"action": "clear"})
            self.send_json(HTTPStatus.OK if result["ok"] else HTTPStatus.BAD_GATEWAY, result)
            return
        parts = [part for part in request.path.removeprefix("/api/collections/").split("/") if part]
        if len(parts) != 2 or parts[0] not in COLLECTIONS:
            self.send_error_json(HTTPStatus.BAD_REQUEST, "删除需要提供资源名称和 id。")
            return
        state = read_state()
        if state[parts[0]].pop(parts[1], None) is None:
            self.send_error_json(HTTPStatus.NOT_FOUND, "记录不存在。")
            return
        write_state(state)
        actor = self.headers.get("X-FM-Admin-Actor", "admin").strip()[:80] or "admin"
        record_audit("delete", parts[0], parts[1], actor)
        self.send_json(HTTPStatus.OK, {"ok": True, "deleted": parts[1]})

    def send_static(self, name: str, head_only: bool = False) -> None:
        static_root = (ROOT / "static").resolve()
        candidate = (static_root / name).resolve()
        if (candidate != static_root and static_root not in candidate.parents) or not candidate.is_file():
            self.send_error_json(HTTPStatus.NOT_FOUND, "页面不存在。")
            return
        _stat = candidate.stat()
        _etag = '"%x-%x"' % (_stat.st_mtime_ns, _stat.st_size)
        if str(self.headers.get("If-None-Match") or "") == _etag and candidate.suffix.lower() != ".html" and candidate.name != "version.json":
            self.send_response(HTTPStatus.NOT_MODIFIED)
            self.send_header("ETag", _etag)
            self.send_header("Cache-Control", "no-store" if _stat.st_size == 0 else ("public, max-age=31536000, immutable" if candidate.parent.name == "fm-assets" else "public, max-age=86400"))
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        body = candidate.read_bytes()
        content_types = {
            ".html": "text/html; charset=utf-8",
            ".css": "text/css; charset=utf-8",
            ".js": "application/javascript; charset=utf-8",
            ".json": "application/json; charset=utf-8",
            ".webmanifest": "application/manifest+json; charset=utf-8",
            ".map": "application/json; charset=utf-8",
            ".png": "image/png",
            ".jpg": "image/jpeg",
            ".jpeg": "image/jpeg",
            ".gif": "image/gif",
            ".svg": "image/svg+xml",
            ".woff2": "font/woff2",
        }
        content_type = content_types.get(candidate.suffix.lower()) or mimetypes.guess_type(candidate.name)[0] or "application/octet-stream"
        if content_type.startswith("text/") and "charset=" not in content_type:
            content_type += "; charset=utf-8"
        # QA P2-4：静态资源（console/pages/ECharts ≈ 732KB+1MB）之前不压缩；
        # 对文本类资源在客户端支持时 gzip（首屏传输可省 60~70%）。按 (mtime,size) 缓存压缩结果，
        # 前端线改文件后 mtime 变化自动失效。
        compressible = (content_type.startswith("text/")
                        or content_type.startswith("application/javascript")
                        or content_type.startswith("application/json")
                        or content_type.startswith("image/svg"))
        accepts_gzip = "gzip" in str(self.headers.get("Accept-Encoding") or "").lower()
        encoding = ""
        if compressible and accepts_gzip and len(body) >= 1024:
            try:
                stat = candidate.stat()
                body, encoding = _static_payload(str(candidate), stat.st_mtime, stat.st_size, body)
            except Exception:  # noqa: BLE001  压缩失败就原样发
                encoding = ""
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        # 缓存策略：HTML 入口与 version.json 绝不缓存（避免旧 SPA 残留）；
        # 带内容 hash 的 fm-assets 可长缓存 immutable；其余静态文件 no-store。
        if candidate.suffix.lower() == ".html" or candidate.name == "version.json":
            self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
            self.send_header("Pragma", "no-cache")
            self.send_header("Expires", "0")
        elif _stat.st_size == 0:
            # 0 字节文件绝不长缓存：曾有空 bundle 带 immutable 被浏览器缓存一年致黑屏。
            self.send_header("Cache-Control", "no-store")
        elif candidate.parent.name == "fm-assets":
            self.send_header("Cache-Control", "public, max-age=31536000, immutable")
        elif candidate.parent.name == "images":
            self.send_header("Cache-Control", "public, max-age=604800")
        else:
            self.send_header("Cache-Control", "public, max-age=86400")
        if candidate.suffix.lower() != ".html" and candidate.name != "version.json":
            self.send_header("ETag", _etag)
        if encoding:
            self.send_header("Content-Encoding", encoding)
            self.send_header("Vary", "Accept-Encoding")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if not head_only:
            self.wfile.write(body)

    def _do_HEAD(self) -> None:
        request = urlparse(self.path)
        if request.path == "/":
            if not self.authorized():
                self.send_response(HTTPStatus.FOUND)
                self.send_header("Location", "/login")
                self.end_headers()
            else:
                self.send_static("index.html", head_only=True)
        elif request.path in ("/login", "/login.html"):
            self.send_static("login.html", head_only=True)
        elif request.path == "/console":
            if not self.authorized():
                self.send_response(HTTPStatus.FOUND)
                self.send_header("Location", "/login")
                self.end_headers()
            else:
                self.send_static("index.html", head_only=True)
        elif request.path.startswith("/static/"):
            self.send_static(request.path.removeprefix("/static/"), head_only=True)
        else:
            self.send_error(HTTPStatus.NOT_FOUND)

    # 顶层兜底：非 v2 路由以前异常直接断连接（浏览器只看到网络错误），
    # 现在统一回 JSON 500（脱敏），细节进错误记录；已开始发响应就不重复发。
    def _dispatch(self, handler) -> None:
        try:
            handler()
        except _BodyTooLarge as exc:
            if getattr(self, "_response_started", False):
                self.close_connection = True
                return
            try:
                self.send_error_json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, str(exc))
            except Exception:
                self.close_connection = True
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:  # noqa: BLE001
            try:
                record_error("http", f"{self.command} {self.path}: {type(exc).__name__}: {exc}")
            except Exception:
                pass
            if getattr(self, "_response_started", False):
                self.close_connection = True
                return
            try:
                self.send_error_json(HTTPStatus.INTERNAL_SERVER_ERROR, "服务内部错误，请稍后重试。")
            except Exception:
                self.close_connection = True

    def do_GET(self) -> None:
        self._dispatch(self._do_GET)

    def do_POST(self) -> None:
        self._dispatch(self._do_POST)

    def do_PUT(self) -> None:
        self._dispatch(self._do_PUT)

    def do_DELETE(self) -> None:
        self._dispatch(self._do_DELETE)

    def do_HEAD(self) -> None:
        self._dispatch(self._do_HEAD)


def _nightly_feed_loop() -> None:
    """群日报自动生成已拆到 group-daily 插件（fmbot on_schedule，
    23:59 当日 + 00:00-00:30 补跑，账本仍 digest-auto.json）；
    本循环只保留夜间经验池喂入。"""
    while True:
        try:
            _feed_nightly_experience()
        except Exception as exc:
            print(f"[forge-feed] {type(exc).__name__}: {exc}", flush=True)
        time.sleep(45)


def _feed_nightly_experience() -> None:
    """自诊断/质检夜间报告自动喂经验池（按 ran_at 去重，只喂新一轮）。"""
    nightly_path = STATE_PATH.parent / "apifuli-nightly.json"
    fed_path = STATE_PATH.parent / "forge-fed.json"
    try:
        nightly = json.loads(nightly_path.read_text(encoding="utf-8"))
    except Exception:
        return
    latest = nightly.get("latest") or {}
    ran_at = str(latest.get("ran_at") or "")
    if not ran_at:
        return
    try:
        fed = json.loads(fed_path.read_text(encoding="utf-8"))
    except Exception:
        fed = {}
    if fed.get("ran_at") == ran_at:
        return
    tasks = latest.get("tasks") or {}
    lessons = []
    def _extract(key: str, report: str) -> str:
        # Feed the actionable tail, not the scoring rubric / table head.
        if key == "qc":
            for marker in ("最该改", "平均分", "主要问题"):
                idx = report.rfind(marker)
                if idx >= 0:
                    return report[idx:idx + 420]
            return report[-420:]
        lines = [ln.strip("- ").strip() for ln in report.splitlines()
                 if any(k in ln for k in ("检查", "优先", "设置", "排查", "失败", "慢"))]
        return "；".join(lines[:3])[:420] or report[:420]
    for key, cat, label in (("diagnose", "auto_diag", "夜间自诊断"), ("qc", "auto_qc", "回复质检"),
                            ("code_review", "code_review", "代码夜审")):
        report = str((tasks.get(key) or {}).get("report") or "").strip()
        if report and "无明显问题" not in report and "跳过夜审" not in report:
            lessons.append((cat, f"{label}（{ran_at[:10]}）：{_extract(key, report)}"))
    if not lessons:
        return
    ok = True
    for cat, lesson in lessons:
        try:
            res = _fmbot_req("POST", "/v1/reflections", {"lesson": lesson, "category": cat}, 10.0)
            if isinstance(res, dict) and res.get("ok") is False:
                ok = False
        except Exception:
            ok = False
    if ok:
        tmp = fed_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps({"ran_at": ran_at, "count": len(lessons)}, ensure_ascii=False), encoding="utf-8")
        tmp.replace(fed_path)
        print(f"[forge-feed] fed {len(lessons)} lessons from {ran_at}", flush=True)


class _QuietThreadingHTTPServer(ThreadingHTTPServer):
    """Suppress noisy tracebacks when browsers drop keep-alive sockets mid-response."""

    def handle_error(self, request, client_address) -> None:
        exc = sys.exc_info()[1]
        if isinstance(exc, (BrokenPipeError, ConnectionResetError, TimeoutError)):
            return
        super().handle_error(request, client_address)


def main() -> None:
    host = os.environ.get("FM_ADMIN_HOST", "127.0.0.1")
    port = int(os.environ.get("FM_ADMIN_PORT", "8090"))
    read_auth()
    threading.Thread(target=_nightly_feed_loop, daemon=True, name="nightly-feed").start()
    print(f"FM Control Center listening on http://{host}:{port}", flush=True)
    srv = _QuietThreadingHTTPServer((host, port), Api)
    srv.daemon_threads = True
    srv.serve_forever()



def _mask_config_payload(payload):
    """只读会话读取 config.toml 时把 api_key/token/secret 之类值打码（2026-11-15 QA P1）。"""
    if not isinstance(payload, dict):
        return payload
    result = dict(payload)
    content = result.get("content")
    if isinstance(content, str):
        masked_lines = []
        for line in content.splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                key = line.split("=", 1)[0].strip().lower()
                if any(hint in key for hint in ("api_key", "apikey", "token", "secret", "password", "passwd", "authorization")):
                    masked_lines.append(line.split("=", 1)[0].rstrip() + ' = "***masked***"')
                    continue
            masked_lines.append(line)
        result["content"] = "\n".join(masked_lines)
        result["masked"] = True
    return result



if __name__ == "__main__":
    main()
