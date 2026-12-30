"""FM 后台 v2 API：一次性补齐「能看能控」所需的数据接口。

设计：
- 已有的 /api/*（overview / logs / models / collections / rpc / domain 代理）继续复用；
- 这里只补缺的：总览聚合、群详情、拟人模式读写、成员反查、消息搜索、
  工具调用审计与统计、番茄小说书架。
- 全部只读为主，唯一写操作是拟人模式的 scopes / proactive 配置（文件格式保持
  bot 侧读取格式不变）。
"""
from __future__ import annotations

import calendar
import csv
import hashlib
import io
import json
import os
import re
import secrets
import shutil
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable
from urllib.parse import urlencode

try:  # Python 3.11+ 自带 tomllib；admin 容器与宿主机运维代理都是 3.11。
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - 老版本 Python 兜底
    tomllib = None  # type: ignore[assignment]

RUNTIME = "/runtime"
BOT_DB = os.path.join(RUNTIME, "cosmobot.sqlite3")
ACTIVE_BOT_DB = os.environ.get("FM_ACTIVE_BOT_DB", "/fmbot-data/fmbot.db")
DAILY_AUDIT_PATH = os.environ.get("FM_DAILY_AUDIT", "/fmbot-data/workspace/daily_audit_latest.md")
HUMANLIKE_DIR = os.path.join(RUNTIME, "humanlike")
GROUP_ALIASES_FILE = "/data/group_aliases.json"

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
    # 只缓存白名单路径，总量封顶淘汰最旧（以前任意 GET 都进缓存且永不淘汰）。
    if path.split("?")[0] not in _COUNTS_CACHE_PATHS:
        return
    import time as _t
    _COUNTS_CACHE[path]=(_t.time(),value)
    while len(_COUNTS_CACHE)>_COUNTS_CACHE_MAX:
        _COUNTS_CACHE.pop(min(_COUNTS_CACHE, key=lambda k: _COUNTS_CACHE[k][0]), None)

def _fmbot_req(method: str, path: str, payload: dict | None = None, timeout: float = 10.0) -> dict:
    import time as _t
    if method=="GET" and path.split("?")[0] in _COUNTS_CACHE_PATHS:
        _ent=_COUNTS_CACHE.get(path)
        if _ent and _t.time()-_ent[0]<(30.0 if "counts" in path or "overview" in path else 60.0):
            return _ent[1]
    from urllib.request import Request, urlopen
    from urllib.error import HTTPError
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
            parsed = json.loads(resp.read().decode("utf-8", errors="replace"))
            if method=="GET" and isinstance(parsed,dict):
                _counts_cache_put(path,parsed)
            return parsed if isinstance(parsed, dict) else {}
    except HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(body)
            return parsed if isinstance(parsed, dict) else {"ok": False, "error": body[:200]}
        except Exception:
            return {"ok": False, "error": f"HTTP {exc.code}: {body[:200]}"}
    except Exception as exc:
        return {"ok": False, "error": f"fmbot unreachable: {exc}"}



def _codex_bridge_cfg() -> dict:
    res = _fmbot_req("POST", "/v1/models", {"action": "codex_bridge_status"}, timeout=4.0)
    return res if isinstance(res, dict) and res.get("ok") else {}


def _selected_profile() -> dict:
    res = _fmbot_req("POST", "/v1/models", {"action": "status"}, timeout=4.0)
    if not isinstance(res, dict) or not res.get("ok"):
        return {}
    profiles = res.get("profiles") or {}
    selected = res.get("selected") or {}
    prof = profiles.get(selected.get("smart")) or {}
    return prof if isinstance(prof, dict) else {}


# ── 模型名统一口径 ──────────────────────────────────────────────
# 真相源优先级：fmbot 选中档案(smart) > agy 桥 active_model > fmbot /v1/config。
# 各页面(概览/技能/模型/插件/顶栏)都从这里取，避免 cfg 里旧的
# gemini-4-hydrogen-medium 与实际回复的 gemini-4-neon-medium 对不上。
_AGY_ACTIVE_CACHE: dict = {"at": 0.0, "model": ""}
_CANON_MODEL_CACHE: dict = {"at": 0.0, "state": {}}


def _model_effort_suffix(model: str) -> str:
    m = str(model or "").strip().lower()
    for suf in ("low", "medium", "high"):
        if m.endswith("-" + suf):
            return suf
    return ""


def _agy_bridge_active_model() -> str:
    now = time.time()
    if now - float(_AGY_ACTIVE_CACHE.get("at") or 0) < 10.0:
        return str(_AGY_ACTIVE_CACHE.get("model") or "")
    model = ""
    try:
        from urllib.request import urlopen as _urlopen
        with _urlopen("http://172.20.0.1:18788/health", timeout=2.0) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
        if isinstance(data, dict):
            model = str(data.get("active_model") or "").strip()
    except Exception:
        model = ""
    _AGY_ACTIVE_CACHE.update({"at": now, "model": model})
    return model


_PRESENCE_CACHE: dict = {"at": 0.0, "state": {}}


def bot_presence() -> dict:
    """侧栏真在线：同时探 fmbot health 与 agy 桥 health（并行，缓存 5s）。
    任一挂了就明说离线；模型名只认桥 health 的 active_model，
    桥离线时模型为空，不拿配置/默认值冒充。"""
    now = time.time()
    cached = _PRESENCE_CACHE.get("state") or {}
    if cached and now - float(_PRESENCE_CACHE.get("at") or 0) < 5.0:
        return dict(cached)
    results: dict = {}

    def _probe(key: str, url: str) -> None:
        try:
            from urllib.request import urlopen as _urlopen
            with _urlopen(url, timeout=2.0) as resp:
                data = json.loads(resp.read().decode("utf-8", "replace"))
            results[key] = data if isinstance(data, dict) else {}
        except Exception as exc:
            results[key] = {"_error": str(exc)[:160]}

    threads = [
        threading.Thread(target=_probe, args=("fmbot", FMBOT_URL + "/health"), daemon=True),
        threading.Thread(target=_probe, args=("bridge", "http://172.20.0.1:18788/health"), daemon=True),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=2.5)
    fb = results.get("fmbot") or {}
    br = results.get("bridge") or {}
    fmbot_online = bool(fb.get("ok"))
    bridge_online = bool(br.get("ok"))
    state = {
        "fmbot_online": fmbot_online,
        "bridge_online": bridge_online,
        "bot_online": bool(fmbot_online and bridge_online),
        "model": str(br.get("active_model") or "") if bridge_online else "",
        "fmbot_model": str(fb.get("active_model") or "") if fmbot_online else "",
        "fmbot_error": "" if fmbot_online else str(fb.get("_error") or "fmbot health 未返回 ok"),
        "bridge_error": "" if bridge_online else str(br.get("_error") or "桥 health 未返回 ok"),
    }
    _PRESENCE_CACHE.update({"at": now, "state": dict(state)})
    return state


def canonical_model_state() -> dict:
    """当前已选/实际模型统一口径：{provider, model, effort, source}，缓存 15s。"""
    now = time.time()
    cached = _CANON_MODEL_CACHE.get("state") or {}
    if cached and now - float(_CANON_MODEL_CACHE.get("at") or 0) < 15.0:
        return dict(cached)
    state: dict = {}
    sel = _selected_profile()
    if sel.get("provider") and sel.get("model"):
        model = str(sel["model"]).strip()
        state = {"provider": str(sel["provider"]).strip().lower(), "model": model,
                 "effort": str(sel.get("effort") or "").strip().lower() or _model_effort_suffix(model),
                 "source": "selected_profile"}
    if not state:
        bridge = _agy_bridge_active_model()
        if bridge:
            state = {"provider": "agy", "model": bridge,
                     "effort": _model_effort_suffix(bridge), "source": "agy_bridge"}
    if not state:
        fb_cfg = _fmbot_req("GET", "/v1/config", timeout=4.0)
        provider = str(fb_cfg.get("primary_provider") or "agy").strip().lower()
        model = str(fb_cfg.get("agy_model") if provider == "agy" else
                    fb_cfg.get("codex_model") if provider == "codex" else
                    fb_cfg.get("deepseek_model") or "").strip()
        state = {"provider": provider, "model": model or "gemini-4-neon-medium",
                 "effort": str(fb_cfg.get("reasoning_effort") or "").strip().lower()
                 or _model_effort_suffix(model),
                 "source": "fmbot_config"}
    _CANON_MODEL_CACHE.update({"at": now, "state": dict(state)})
    return state


def _load_group_aliases() -> dict[str, str]:
    try:
        with open(GROUP_ALIASES_FILE, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        if isinstance(data, dict):
            return {str(k).strip(): str(v).strip() for k, v in data.items() if str(k).strip() and str(v).strip()}
    except Exception:
        pass
    return {}


def group_rename(group_id: object, name: object, actor: str = "admin") -> dict:
    gid = str(group_id or "").strip()
    if not gid or len(gid) > 128:
        raise ApiError("非法的群/会话 ID", 400)
    clean_name = str(name or "").strip()[:80]
    aliases = _load_group_aliases()
    if clean_name:
        aliases[gid] = clean_name
    else:
        aliases.pop(gid, None)
    os.makedirs(os.path.dirname(GROUP_ALIASES_FILE), exist_ok=True)
    tmp = GROUP_ALIASES_FILE + ".tmp-" + secrets.token_hex(4)
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(aliases, handle, ensure_ascii=False, indent=2)
    os.replace(tmp, GROUP_ALIASES_FILE)
    return {"group_id": gid, "name": clean_name, "saved": True}


# ── 基础读取 ──────────────────────────────────────────────
def _bot_db() -> sqlite3.Connection:
    # The runtime directory is mounted read-only in fm-admin. SQLite cannot
    # create its journal/shm files there, so use a fresh immutable read handle.
    return sqlite3.connect(f"file:{BOT_DB}?mode=ro&immutable=1", uri=True, timeout=5)


def _ensure_recorded_at_index() -> None:
    """analytics/export 区间查询用 INDEXED BY ix_chat_log_recorded_at；
    回退库缺索引时在导入时补建（已建则一次 sqlite_master 查询即返回）。"""
    try:
        conn = sqlite3.connect(BOT_DB, timeout=30)
        try:
            conn.execute("PRAGMA busy_timeout=30000")
            row = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='index' AND name='ix_chat_log_recorded_at'"
            ).fetchone()
            if not row:
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS ix_chat_log_recorded_at ON chat_log(recorded_at)")
                conn.commit()
        finally:
            conn.close()
    except Exception:
        pass


_ensure_recorded_at_index()


def _query(sql: str, params: tuple = ()) -> list[dict]:
    try:
        conn = _bot_db()
    except Exception:
        return []
    try:
        conn.row_factory = sqlite3.Row
        return [dict(row) for row in conn.execute(sql, params).fetchall()]
    except Exception:
        return []
    finally:
        conn.close()


def _read(path: str, limit: int = 200000) -> str:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            return handle.read(limit)
    except OSError:
        return ""


def _write(path: str, text: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(text)


def _toml(path: str) -> dict:
    values: dict[str, Any] = {}
    section = ""
    for line in _read(path).splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("[") and stripped.endswith("]"):
            section = stripped[1:-1].strip()
            continue
        if "=" not in stripped:
            continue
        key, _, raw = stripped.partition("=")
        raw = raw.strip()
        if raw.startswith('"') and raw.endswith('"'):
            raw = raw[1:-1]
        values[f"{section}.{key.strip()}" if section else key.strip()] = raw
    return values


def _config() -> dict:
    raw = _toml(os.path.join(RUNTIME, "config.toml"))
    def pick(key: str) -> str:
        for prefix in ("handler.ask.", "agent.", ""):
            value = raw.get(prefix + key)
            if value:
                return value
        return ""

    base = {k: pick(k) for k in
            ("agent_max_turns", "recent_chat_context_max_chars",
             "recent_chat_context_limit", "recent_chat_context_minutes")}
    chat_models = {k: v for k, v in raw.items() if k.startswith("llm.chat_provider")}
    image_models = {k: v for k, v in raw.items() if k.startswith("llm.image_provider")}
    ask = {k: v for k, v in raw.items() if k.startswith("handler.ask")}
    return {"base": base, "chat_models": chat_models, "image_models": image_models, "ask": ask}


# ── 拟人模式 ──────────────────────────────────────────────
def _domain_humanlike_get() -> dict | None:
    try:
        from urllib.request import urlopen
        with urlopen("http://fm-domain:8077/humanlike", timeout=2.5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    return None


def _domain_humanlike_set(scope: str, enabled: bool) -> None:
    try:
        from urllib.request import Request, urlopen
        req = Request(
            "http://fm-domain:8077/humanlike",
            data=json.dumps({"scope": scope, "enabled": enabled}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urlopen(req, timeout=2.5) as resp:
            resp.read()
    except Exception:
        pass


def humanlike_scopes() -> list[str]:
    dom = _domain_humanlike_get()
    if dom and isinstance(dom.get("scopes"), list):
        return [str(s).strip() for s in dom["scopes"] if str(s).strip()]
    raw = _read(os.path.join(HUMANLIKE_DIR, "proactive.txt"), 8192)
    scopes: list[str] = []
    for row in raw.splitlines():
        key = (row.split("\t")[0] if "\t" in row else row.split(" ")[0]).strip()
        if key and key not in scopes:
            scopes.append(key)
    return scopes


def humanlike_state() -> dict:
    scopes = humanlike_scopes()
    sticky = [line.strip() for line in _read(os.path.join(HUMANLIKE_DIR, "scopes.txt")).splitlines() if line.strip()]
    proactive_rows = []
    for row in _read(os.path.join(HUMANLIKE_DIR, "proactive.txt"), 8192).splitlines():
        parts = [p.strip() for p in row.split("\t")]
        if len(parts) >= 4:
            proactive_rows.append({"scope": parts[0], "date": parts[1], "limit": parts[2], "ts": parts[3]})
    files = []
    try:
        files = sorted(os.listdir(HUMANLIKE_DIR))
    except OSError:
        pass
    return {"scopes": scopes, "scope_count": len(scopes), "scope_file": sticky,
            "proactive": proactive_rows, "files": files}


def humanlike_set_scopes(scopes: list[str]) -> dict:
    clean = [s.strip() for s in scopes if isinstance(s, str) and s.strip()]
    before = set(humanlike_scopes())
    after = set(clean)
    for sc in after - before:
        _domain_humanlike_set(sc, True)
    for sc in before - after:
        _domain_humanlike_set(sc, False)
    _write(os.path.join(HUMANLIKE_DIR, "scopes.txt"), "\n".join(clean) + ("\n" if clean else ""))
    now = int(time.time())
    today = time.strftime("%Y-%m-%d")
    rows = []
    for scope in clean:
        rows.append(f"{scope}\t{today}\t20\t{now}")
    _write(os.path.join(HUMANLIKE_DIR, "proactive.txt"), "\n".join(rows) + ("\n" if rows else ""))
    return humanlike_state()


# ── 成员与消息 ────────────────────────────────────────────
def member_search(query: str, limit: int = 30000) -> dict:
    fb = _fmbot_req("GET", "/v1/admin/members?" + urlencode({"q": query or "", "limit": min(1000, max(1, int(limit or 50)))}))
    if isinstance(fb.get("matches"), list):
        return fb
    query = (query or "").strip()
    if not query:
        return {"matches": []}
    limit = max(1, min(60000, limit))
    rows = _query(
        "SELECT sender_id, sender_username, recorded_at FROM chat_log "
        "WHERE is_bot=0 AND sender_id IS NOT NULL "
        "AND (sender_username LIKE ? OR sender_id = ?) "
        "ORDER BY id DESC LIMIT ?",
        (f"%{query}%", query, limit),
    )
    ids: list[str] = []
    for row in rows:
        sid = row["sender_id"] or ""
        if sid and sid not in ids:
            ids.append(sid)
    matches = []
    for sid in ids[:8]:
        names = _query(
            "SELECT DISTINCT sender_username FROM chat_log "
            "WHERE sender_id=? AND sender_username IS NOT NULL ORDER BY sender_username",
            (sid,),
        )
        count = _query("SELECT COUNT(*) n FROM chat_log WHERE sender_id=?", (sid,))
        last = _query("SELECT MAX(recorded_at) at FROM chat_log WHERE sender_id=?", (sid,))
        matches.append({
            "user_id": sid,
            "aliases": [n["sender_username"] for n in names],
            "messages": int(count[0]["n"]) if count else 0,
            "last_seen": str((last[0]["at"] if last else "") or "")[:19],
        })
    return {"matches": matches}


def _parse_image_urls(raw: object) -> list[dict]:
    text = str(raw or "").strip()
    if not text or text == "[]":
        return []
    tokens: list[str] = []
    if text.startswith("["):
        try:
            arr = json.loads(text)
            if isinstance(arr, list):
                tokens = [str(x).strip() for x in arr if str(x).strip()]
        except Exception:
            tokens = []
    if not tokens:
        tokens = [t.strip() for t in re.split(r"[\s,;]+", text) if t.strip()]
    out: list[dict] = []
    for tok in tokens:
        if tok.startswith("media:"):
            fid = tok[6:].strip()
            if fid:
                out.append({"kind": "media", "id": fid, "src": "/api/v2/media?id=" + fid})
        elif tok.startswith("http://") or tok.startswith("https://"):
            out.append({"kind": "url", "id": "", "src": tok})
    return out


def media_file_read(file_id: str) -> tuple[bytes, str]:
    fid = str(file_id or "").strip()
    if not fid or len(fid) > 128 or not re.match(r"^[A-Za-z0-9._-]+$", fid):
        raise ApiError("非法的媒体文件 ID", 400)
    rows = _query("SELECT mime_type, path FROM media_files WHERE file_id = ? LIMIT 1", (fid,))
    if not rows:
        raise ApiError("媒体文件不存在：" + fid, 404)
    rel_path = str(rows[0].get("path") or "").lstrip("/\\")
    mime = str(rows[0].get("mime_type") or "image/png")
    root_real = os.path.realpath(RUNTIME)
    target = os.path.realpath(os.path.join(root_real, rel_path))
    if not (target == root_real or target.startswith(root_real + os.sep)):
        raise ApiError("非法媒体路径", 403)
    if not os.path.isfile(target):
        raise ApiError("磁盘上找不到媒体文件：" + rel_path, 404)
    with open(target, "rb") as handle:
        return handle.read(), mime


def message_search(query: str, chat: str, days: int, limit: int, offset: int = 0,
                   has_images: bool = False, bot_only: bool = False) -> dict:
    limit = max(1, min(200, int(limit or 100)))
    offset = max(0, min(100000, int(offset or 0)))
    days = max(0, min(3650, int(days or 0)))
    fb = _fmbot_req("GET", "/v1/admin/messages?" + urlencode({
        "q": query or "",
        "chat": chat or "",
        "days": days,
        "limit": limit,
        "offset": offset,
        "has_images": "1" if has_images else "0",
        "bot": "1" if bot_only else "0",
    }))
    if isinstance(fb.get("rows"), list):
        return fb
    where = " WHERE 1=1"
    params: list[Any] = []
    if query:
        where += " AND body_text LIKE ?"
        params.append(f"%{query}%")
    if chat:
        where += " AND chat_id = ?"
        params.append(chat)
    if days > 0:
        where += " AND recorded_at >= datetime('now', ?)"
        params.append(f"-{days} days")
    if has_images:
        where += " AND image_urls IS NOT NULL AND image_urls != '' AND image_urls != '[]'"
    if bot_only:
        where += " AND is_bot = 1"

    total_rows = _query("SELECT COUNT(*) n FROM chat_log" + where, tuple(params))
    total = int(total_rows[0]["n"]) if total_rows else 0

    sql = ("SELECT id, platform_key, kind_key, chat_id, sender_id, sender_username, is_bot, body_text, recorded_at, image_urls "
           "FROM chat_log" + where + " ORDER BY id DESC LIMIT ? OFFSET ?")
    rows = _query(sql, tuple(params) + (limit, offset))
    for row in rows:
        row["images"] = _parse_image_urls(row.get("image_urls"))
    return {"rows": rows, "count": len(rows), "total": total, "limit": limit, "offset": offset}


# ── 工具审计 ──────────────────────────────────────────────
def _audit_events(kind: str, days: int, limit: int) -> list[dict]:
    sql = "SELECT event_json, occurred_at FROM audit_log WHERE event_kind=? AND occurred_at >= ? ORDER BY id DESC LIMIT ?"
    since = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(time.time() - max(1, days) * 86400))
    rows = _query(sql, (kind, since, max(1, min(2000, limit))))
    out = []
    for row in rows:
        try:
            payload = json.loads(row["event_json"])
        except Exception:
            continue
        out.append({"at": str(row["occurred_at"])[:19], "event": payload})
    return out


def tools_audit(days: int, tool: str, status: str, limit: int) -> dict:
    days = max(1, min(90, int(days or 7)))
    limit = max(1, min(500, int(limit or 200)))
    fb = _fmbot_req("GET", "/v1/admin/tools?" + urlencode({"days": days, "tool": tool or "", "status": status or "", "limit": limit}))
    if isinstance(fb.get("audit_rows"), list):
        rows = fb["audit_rows"]
        return {"rows": rows, "count": len(rows)}
    events = _audit_events("tool_call_finished", days, limit)
    rows = []
    for item in events:
        payload = item["event"] or {}
        name = payload.get("toolName") or (payload.get("toolCall") or {}).get("name") or ""
        state = payload.get("status") or ""
        if tool and tool not in name:
            continue
        if status and status != state:
            continue
        rows.append({"at": item["at"], "tool": name, "status": state,
                     "result": str(payload.get("result") or "")[:400]})
    return {"rows": rows, "count": len(rows)}


def tools_stats(days: int) -> dict:
    days = max(1, min(90, int(days or 7)))
    fb = _fmbot_req("GET", "/v1/admin/tools?" + urlencode({"days": days, "limit": 200}))
    if isinstance(fb.get("stats_rows"), list):
        rows = fb["stats_rows"]
        return {"rows": rows, "total_calls": int(fb.get("total_calls") or sum(int(r.get("calls") or 0) for r in rows))}
    events = _audit_events("tool_call_finished", days, 5000)
    stats: dict[str, dict] = {}
    for item in events:
        payload = item["event"] or {}
        name = payload.get("toolName") or (payload.get("toolCall") or {}).get("name") or "unknown"
        state = payload.get("status") or "unknown"
        entry = stats.setdefault(name, {"tool": name, "calls": 0, "failures": 0, "last": ""})
        entry["calls"] += 1
        if state not in ("ok", "success"):
            entry["failures"] += 1
        entry["last"] = max(str(entry["last"] or ""), str(item["at"] or ""))
    rows = sorted(stats.values(), key=lambda e: -e["calls"])
    return {"rows": rows, "total_calls": sum(r["calls"] for r in rows)}


# ── 群 ───────────────────────────────────────────────────
def _parse_features_json(raw: object) -> dict:
    if isinstance(raw, dict):
        return raw
    try:
        data = json.loads(str(raw or "{}"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def watch_summary(goals: list | None = None, now: float | None = None) -> dict:
    """盯梢到期提醒+执行结果汇总（供概览页使用）。

    数据来源：fmbot GET /v1/goals（goals 为 None 时内部拉取）。
    返回字段（概览页直接消费）：
      total/active/paused/completed: 各状态计数
      overdue: 已到期未巡检的 active 目标数；due_soon: 30 分钟内到期数
      next_due_at: 最近一次到期 epoch（无则 None）；next_due_in_sec: 距到期秒数（负=已过期）
      items[]: {id,title,status,interval_min,last_run_at,next_run_at,due_in_sec,
                overdue,due_soon,last_result}
      alerts[]: 需提醒项（overdue 或 due_soon），结构同 items 并带 level: overdue|due_soon
    next_run_at 推算：last_run_at + interval_min*60；从未巡检则 created_at + interval_min*60。
    """
    if goals is None:
        fb = _fmbot_req("GET", "/v1/goals", None, 4.0)
        goals = fb.get("goals") if isinstance(fb, dict) and isinstance(fb.get("goals"), list) else []
    ts = float(now if now is not None else time.time())
    items = []
    for g in goals or []:
        if not isinstance(g, dict):
            continue
        interval = int(g.get("interval_min") or 60)
        last_run = g.get("last_run_at") or g.get("last_run") or None
        created = g.get("created_at") or None
        base = last_run or created
        next_run = (float(base) + interval * 60) if base else None
        due_in = int(next_run - ts) if next_run else None
        status = str(g.get("status") or "active")
        items.append({
            "id": str(g.get("id") or ""), "title": str(g.get("title") or ""),
            "status": status, "interval_min": interval,
            "last_run_at": float(last_run) if last_run else None,
            "created_at": float(created) if created else None,
            "next_run_at": next_run, "due_in_sec": due_in,
            "overdue": bool(status == "active" and due_in is not None and due_in < 0),
            "due_soon": bool(status == "active" and due_in is not None and 0 <= due_in <= 1800),
            "last_result": str(g.get("last_result") or "")[:500],
        })
    items.sort(key=lambda x: (x["next_run_at"] is None, x["next_run_at"] or 0))
    alerts = [{**it, "level": "overdue" if it["overdue"] else "due_soon"}
              for it in items if it["overdue"] or it["due_soon"]]
    upcoming = [it for it in items if it["status"] == "active" and it["next_run_at"]]
    return {
        "total": len(items),
        "active": sum(1 for i in items if i["status"] == "active"),
        "paused": sum(1 for i in items if i["status"] == "paused"),
        "completed": sum(1 for i in items if i["status"] == "completed"),
        "overdue": sum(1 for i in items if i["overdue"]),
        "due_soon": sum(1 for i in items if i["due_soon"]),
        "next_due_at": upcoming[0]["next_run_at"] if upcoming else None,
        "next_due_in_sec": upcoming[0]["due_in_sec"] if upcoming else None,
        "items": items, "alerts": alerts, "now": ts,
        "source": "fmbot:/v1/goals",
    }


_FALLBACK_GROUP_COUNTS_CACHE: dict = {"at": 0.0, "counts": {}, "chat_groups": set()}
_FALLBACK_GROUP_COUNTS_LOCK = threading.Lock()


def _fallback_group_counts(ttl: float = 30.0) -> tuple[dict, set]:
    """counts 接口不可用时的回退：chat_log 全表 GROUP BY 只扫一遍，结果缓存 30 秒。

    主路径走 fmbot /v1/admin/groups/counts（本身 15 秒缓存）；回退以前每请求
    扫两遍全表（计数 + DISTINCT 群），慢且无缓存。
    """
    now = time.time()
    with _FALLBACK_GROUP_COUNTS_LOCK:
        if now - float(_FALLBACK_GROUP_COUNTS_CACHE["at"] or 0) < ttl:
            return (dict(_FALLBACK_GROUP_COUNTS_CACHE["counts"]),
                    set(_FALLBACK_GROUP_COUNTS_CACHE["chat_groups"]))
    rows = _query(
        "SELECT chat_id, COUNT(*) n, "
        "MAX(CASE WHEN kind_key='ChatGroup' THEN 1 ELSE 0 END) is_group "
        "FROM chat_log WHERE chat_id IS NOT NULL GROUP BY chat_id")
    counts = {str(row.get("chat_id")): int(row.get("n") or 0) for row in rows}
    chat_groups = {str(row.get("chat_id")) for row in rows if row.get("is_group")}
    with _FALLBACK_GROUP_COUNTS_LOCK:
        _FALLBACK_GROUP_COUNTS_CACHE.update(at=now, counts=counts, chat_groups=chat_groups)
    return dict(counts), set(chat_groups)


def _safe_call(fn: Callable[[], Any], default: Any) -> Any:
    try:
        return fn()
    except Exception:
        return default


def groups_overview(domain: Callable[[str], Any]) -> dict:
    scopes = set(humanlike_scopes())
    # 四个外呼并行：domain 群列表 / fmbot counts / config / behavior 开关，
    # 以前串行叠加，任一慢就拖住整页。
    with ThreadPoolExecutor(max_workers=4) as pool:
        f_raw = pool.submit(_safe_call, lambda: domain("/groups"), {})
        f_counts = pool.submit(_fmbot_req, "GET", "/v1/admin/groups/counts")
        f_cfg = pool.submit(_fmbot_req, "GET", "/v1/config", None, 4.0)
        f_beh = pool.submit(_fmbot_req, "GET", "/v1/behavior/overview", None, 6.0)
        raw = f_raw.result() or {}
        fb_gc = f_counts.result() or {}
        _cfg = f_cfg.result() or {}
        _beh = f_beh.result() or {}
    items = raw.get("groups") or raw.get("data") or raw
    if isinstance(items, dict):
        items = items.get("groups", [])
    if isinstance(fb_gc.get("counts"), dict):
        counts = {str(k): int(v) for k, v in fb_gc["counts"].items()}
        chat_groups = {str(x) for x in (fb_gc.get("chat_groups") or [])}
    else:
        counts, chat_groups = _fallback_group_counts()

    by_id: dict[str, dict] = {}
    for group in items if isinstance(items, list) else []:
        gid = str(group.get("group_id") or group.get("id") or "").strip()
        if not gid:
            continue
        by_id[gid] = {
            "group_id": gid,
            "name": group.get("display_name") or group.get("name") or gid,
            "status": group.get("status") or "",
            "humanlike": f"qq:group:{gid}" in scopes,
            "features": group.get("features") if isinstance(group.get("features"), dict) else _parse_features_json(group.get("features_json")),
            "messages": int(counts.get(gid) or 0),
        }
    for gid in chat_groups:
        if gid and gid not in by_id:
            by_id[gid] = {
                "group_id": gid,
                "name": gid,
                "status": "chat_log",
                "humanlike": f"qq:group:{gid}" in scopes,
                "features": {},
                "messages": int(counts.get(gid) or 0),
            }
    for sc in scopes:
        if sc.startswith("qq:group:"):
            gid = sc[len("qq:group:"):].strip()
            if gid and gid not in by_id:
                by_id[gid] = {
                    "group_id": gid,
                    "name": gid,
                    "status": "humanlike",
                    "humanlike": True,
                    "features": {},
                    "messages": int(counts.get(gid) or 0),
                }
    # 每群开关总览字段（集成）：复读取 domain features、拟人取 scopes、
    # 白名单取 fmbot active_groups、存图取 behavior overview 的 saved_image map，四项均可真切换。
    _active = {str(x) for x in (_cfg.get("active_groups") or [])} if isinstance(_cfg, dict) else set()
    _stash = _beh.get("saved_image") if isinstance(_beh, dict) and isinstance(_beh.get("saved_image"), dict) else {}
    for _gid, _it in by_id.items():
        _feats = _it.get("features") if isinstance(_it.get("features"), dict) else {}
        _it["switches"] = {
            "repeat": {"enabled": bool(_feats.get("repeat", True)), "writable": True, "source": "domain:/group-capability"},
            "humanlike": {"enabled": bool(_it.get("humanlike")), "writable": True, "source": "humanlike scopes"},
            "whitelist": {"enabled": (_gid in _active), "writable": True,
                          "source": "fmbot active_groups（behavior/group active）"},
            "image_stash": {"enabled": bool(_stash.get(_gid, True)), "writable": True,
                            "source": "fmbot saved_image kv（behavior/group saved_image_enabled）"},
        }
    aliases = _load_group_aliases()
    for gid, alias in aliases.items():
        if gid in by_id:
            by_id[gid]["name"] = alias
    result = sorted(by_id.values(), key=lambda r: -r["messages"])
    # _switch_ctx 供 app.py groups 路由给 OneBot 独有群补开关时复用，
    # 免得 config/behavior 再外呼一遍；路由层会 pop 掉，不下发前端。
    return {"groups": result,
            "_switch_ctx": {"active_groups": sorted(_active), "saved_image": _stash}}


def group_detail(group_id: str, domain: Callable[[str], Any]) -> dict:
    fb = _fmbot_req("GET", "/v1/admin/groups/detail?" + urlencode({"group_id": group_id}))
    if "messages" in fb and isinstance(fb.get("recent"), list):
        return {
            "group_id": group_id,
            "humanlike": f"qq:group:{group_id}" in set(humanlike_scopes()),
            "messages": int(fb.get("messages") or 0),
            "recent": fb.get("recent") or [],
            "top_senders": fb.get("top_senders") or [],
            "domain_state": domain(f"/group-state?group_id={group_id}") or {},
        }
    detail = {
        "group_id": group_id,
        "humanlike": f"qq:group:{group_id}" in set(humanlike_scopes()),
        "messages": _query("SELECT COUNT(*) n FROM chat_log WHERE chat_id=?", (group_id,))[0]["n"]
        if _query("SELECT COUNT(*) n FROM chat_log WHERE chat_id=?", (group_id,)) else 0,
        "recent": _query(
            "SELECT sender_username, body_text, is_bot, recorded_at FROM chat_log WHERE chat_id=? "
            "ORDER BY id DESC LIMIT 30", (group_id,)),
        "top_senders": _query(
            "SELECT sender_username, COUNT(*) n FROM chat_log WHERE chat_id=? AND is_bot=0 "
            "GROUP BY sender_id ORDER BY n DESC LIMIT 10", (group_id,)),
        "domain_state": domain(f"/group-state?group_id={group_id}") or {},
    }
    return detail



def _post_domain(path: str, payload: dict) -> dict:
    """domain 的 /novel/* 是 POST 接口，后台这边补一个 POST 客户端。"""
    import urllib.request
    base = os.environ.get("FM_DOMAIN_URL", "http://fm-domain:8077").rstrip("/")
    body = json.dumps(payload or {}).encode("utf-8")
    request = urllib.request.Request(base + path, data=body,
                                     headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            data = json.loads(response.read().decode("utf-8", "replace"))
        return data if isinstance(data, dict) else {"ok": False}
    except Exception as exc:
        return {"ok": False, "error": f"{exc}"}


# ── 番茄书架 ──────────────────────────────────────────────
def novels(domain: getattr) -> dict:
    result = _post_domain("/novel/stats", {})
    if isinstance(result, dict) and result.get("ok"):
        return result
    return {"ok": False, "error": result.get("error") if isinstance(result, dict) else "未知错误"}


def novel_detail(book_id: str, domain: Callable[[str], Any]) -> dict:
    return domain(f"/novel/book?book_id={book_id}") or {}


def overview(domain: Callable[[str], Any], rpc: Callable[[str, Any], Any]) -> dict:
    config = _config()
    chat_models = [v for k, v in config["chat_models"].items() if k.endswith(".model")]
    efforts = [v for k, v in config["chat_models"].items() if k.endswith(".reasoning_effort")]
    # 概览外呼并行（domain health/stats、fmbot overview/config/选中档案、
    # 拟人/盯梢/工具统计互不依赖），以前全串行。
    with ThreadPoolExecutor(max_workers=8) as pool:
        f_health = pool.submit(_safe_call, lambda: domain("/health"), {})
        f_stats = pool.submit(_safe_call, lambda: domain("/stats"), {})
        f_fb_ov = pool.submit(_fmbot_req, "GET", "/v1/admin/overview")
        f_fb_cfg = pool.submit(_fmbot_req, "GET", "/v1/config")
        f_sel = pool.submit(_safe_call, _selected_profile, {})
        f_hl = pool.submit(_safe_call, humanlike_state, {})
        f_watch = pool.submit(_safe_call, watch_summary, {})
        f_tools = pool.submit(_safe_call, lambda: tools_stats(7), {})
        health = f_health.result() or {}
        stats = f_stats.result() or {}
        fb_ov = f_fb_ov.result() or {}
        fb_cfg = f_fb_cfg.result() or {}
        _sel = f_sel.result() or {}
        _humanlike = f_hl.result() or {}
        _watch = f_watch.result() or {}
        _tools = f_tools.result() or {}
    inner = stats.get("data") if isinstance(stats, dict) else None
    stats = inner if isinstance(inner, dict) else stats if isinstance(stats, dict) else {}
    if "messages" in fb_ov:
        counts = {
            "messages": int(fb_ov.get("messages") or 0),
            "bot_messages": int(fb_ov.get("bot_messages") or 0),
            "senders": int(fb_ov.get("senders") or 0),
        }
        last_at = str(fb_ov.get("last_at") or "")[:19]
    else:
        counts = {}
        for row in _query("SELECT COUNT(*) n FROM chat_log"):
            counts["messages"] = row["n"]
        for row in _query("SELECT COUNT(*) n FROM chat_log WHERE is_bot=1"):
            counts["bot_messages"] = row["n"]
        for row in _query("SELECT COUNT(DISTINCT sender_id) n FROM chat_log WHERE is_bot=0"):
            counts["senders"] = row["n"]
        last = _query("SELECT MAX(recorded_at) at FROM chat_log")
        last_at = str((last[0]["at"] if last else "") or "")[:19]
    active_p = str(fb_cfg.get("primary_provider") or "")
    active_m = (
        fb_cfg.get("agy_model") or "gemini-4-neon-medium" if active_p == "agy" else
        fb_cfg.get("codex_model") or "gpt-6.2-sol" if active_p == "codex" else
        fb_cfg.get("deepseek_model") or "deepseek-chat" if active_p == "deepseek" else
        (chat_models[0] if chat_models else "")
    )
    if active_p == "codex":
        _bridge = _codex_bridge_cfg()
        if _bridge.get("model"):
            active_m = str(_bridge["model"]).strip()
    if _sel.get("provider") and _sel["provider"] != "codex" and _sel.get("model"):
        active_p = str(_sel["provider"]).strip().lower()
        active_m = str(_sel["model"]).strip()
    elif active_p in ("agy", "agy-acp", "") and str(_sel.get("provider") or "").lower() != "codex":
        # 无选中档案时以 agy 桥 active_model 为准，不拿 cfg 旧值冒充
        _bridge_m = _agy_bridge_active_model()
        if _bridge_m:
            active_p = "agy"
            active_m = _bridge_m
    _effort = str(_sel.get("effort") or "").strip().lower() or _model_effort_suffix(str(active_m)) \
        or str(fb_cfg.get("reasoning_effort") or (efforts[0] if efforts else ""))
    return {
        "config": _mask_secret_values(config),
        "chat_model": active_m,
        "active_model": active_m,
        "agy_model": active_m if active_p in ("agy", "agy-acp") else _agy_bridge_active_model(),
        "primary_provider": active_p,
        "reasoning_effort": _effort,
        "health": health,
        "stats": stats,
        "chat": {**counts, "last_at": last_at},
        "humanlike": _humanlike,
        "watch": _watch,
        "tools": _tools,
        "now": time.time(),
    }




# ── 数据浏览器：任意表 ────────────────────────────────────
BROWSE_TABLES = {
    "chat_log": ("聊天记录", ["chat_id", "sender_id", "sender_username", "is_bot", "body_text", "recorded_at"]),
    "audit_log": ("审计事件", ["event_kind", "occurred_at", "event_json"]),
    "sessions": ("会话", None),
    "session_messages": ("会话消息", None),
    "threads": ("话题线程", None),
    "media_files": ("媒体文件", None),
    "resources": ("资源", None),
    "scheduled_messages": ("定时消息", None),
    "lifecycle_actions": ("生命周期动作", None),
}


def browse_tables() -> dict:
    out = []
    for name, (label, cols) in BROWSE_TABLES.items():
        count = _query(f"SELECT COUNT(*) n FROM {name}")
        out.append({"table": name, "label": label, "rows": int(count[0]["n"]) if count else 0,
                    "columns": cols or []})
    return {"tables": out}


def browse_rows(table: str, q: str, limit: int, offset: int) -> dict:
    if table not in BROWSE_TABLES:
        # QA P2-3：以前返回 200 + {"ok":true,"data":{"error":...}}，前端会当成“空数据”；
        # 统一成 400 + {"ok":false,"error":...}（与其他接口错误语义一致）。
        raise ApiError("不允许浏览该表：%s（可用表：%s）"
                       % (table or "(空)", " / ".join(sorted(BROWSE_TABLES))), 400)
    limit = max(1, min(300, limit))
    offset = max(0, offset)
    sql = f"SELECT * FROM {table}"
    params: list[Any] = []
    if q:
        sql += " WHERE CAST((" + ("body_text" if table == "chat_log" else "event_json" if table == "audit_log" else "rowid") + ") AS TEXT) LIKE ?"
        params.append(f"%{q}%")
    sql += " LIMIT ? OFFSET ?"
    params += [limit, offset]
    rows = _query(sql, tuple(params))
    total = _query(f"SELECT COUNT(*) n FROM {table}")
    clean = []
    for row in rows:
        item = {}
        for key, value in row.items():
            if isinstance(value, bytes):
                item[key] = f"<{len(value)} bytes>"
            elif isinstance(value, str) and len(value) > 500:
                item[key] = value[:500] + "…"
            else:
                item[key] = value
        clean.append(item)
    return {"table": table, "rows": clean, "total": int(total[0]["n"]) if total else 0,
            "limit": limit, "offset": offset}


def all_members(limit: int = 500) -> dict:
    fb = _fmbot_req("GET", "/v1/admin/members?" + urlencode({"limit": limit}))
    if isinstance(fb.get("items"), list):
        members = [{
            "user_id": str(it.get("sender_id") or ""),
            "messages": int(it.get("messages") or 0),
            "last_at": str(it.get("last_seen") or ""),
            "aliases": [str(it.get("name") or it.get("sender_id") or "")],
        } for it in fb["items"] if it.get("sender_id")]
        return {"members": members, "count": len(members)}
    rows = _query(
        "SELECT sender_id, sender_username, COUNT(*) n, MAX(recorded_at) last_at "
        "FROM chat_log WHERE is_bot=0 AND sender_id IS NOT NULL "
        "GROUP BY sender_id ORDER BY n DESC LIMIT ?",
        (max(1, min(2000, limit)),),
    )
    seen: dict[str, dict] = {}
    for row in rows:
        sid = row["sender_id"]
        entry = seen.setdefault(sid, {"user_id": sid, "messages": 0, "last_at": "", "aliases": []})
        entry["messages"] += int(row["n"])
        name = row["sender_username"] or ""
        if name and name not in entry["aliases"]:
            entry["aliases"].append(name)
        if str(row["last_at"] or "") > entry["last_at"]:
            entry["last_at"] = str(row["last_at"] or "")[:19]
    return {"members": sorted(seen.values(), key=lambda e: -e["messages"]), "count": len(seen)}


# ── 统一错误类型（app.py 里转换成 HTTP 状态码 + {"ok":false,"error":...}）──
class ApiError(Exception):
    """业务错误：带上 HTTP 状态码，交给 app.py 的 v2 分派统一返回。"""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.message = str(message)
        self.status = int(status)


# ── 时区工具：库里的 DATETIME 都是 UTC 文本（"2026-11-14 14:52:14.649+0000"）──
LOCAL_OFFSET_HOURS = 8  # 服务器 TZ=Asia/Shanghai，库里存 UTC


def _local_time(value: object) -> str:
    text = str(value or "")[:19]
    try:
        epoch = calendar.timegm(time.strptime(text, "%Y-%m-%d %H:%M:%S"))
    except ValueError:
        return text
    return time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(epoch + LOCAL_OFFSET_HOURS * 3600))


def _day_window(days: int) -> tuple[int, str, list[str]]:
    """返回 (天数, UTC 起点字符串, 本地日期列表)，用于补零连续日期。"""
    try:
        days = int(days or 14)
    except (TypeError, ValueError):
        days = 14
    days = max(1, min(90, days))
    local_now = time.time() + LOCAL_OFFSET_HOURS * 3600
    today_start = local_now - (local_now % 86400)
    first_local = today_start - (days - 1) * 86400
    since = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(first_local - LOCAL_OFFSET_HOURS * 3600))
    dates = [time.strftime("%Y-%m-%d", time.gmtime(first_local + i * 86400)) for i in range(days)]
    return days, since, dates


def _int_param(value: object, default: int, low: int, high: int) -> int:
    try:
        number = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        number = default
    return max(low, min(high, number))


def _group_names(domain: Any) -> dict[str, str]:
    """从 fm-domain 的 /groups 取群名，并合并后台自定义群备注名。"""
    names: dict[str, str] = {}
    if callable(domain):
        try:
            result = domain("/groups") or {}
        except Exception:
            result = {}
        items = result.get("data") if isinstance(result, dict) else result
        if isinstance(items, dict):
            items = items.get("groups") or items.get("data") or []
        for group in items if isinstance(items, list) else []:
            if not isinstance(group, dict):
                continue
            gid = str(group.get("group_id") or group.get("id") or "").strip()
            name = str(group.get("display_name") or group.get("name") or "").strip()
            if gid and name:
                names[gid] = name
    names.update(_load_group_aliases())
    return names


def _chat_label(chat_id: str, kind: str, names: dict[str, str]) -> str:
    name = names.get(str(chat_id)) or ""
    if name:
        return name
    return ("私聊 " if "Private" in (kind or "") else "群 ") + str(chat_id)


# ── 图表数据（聊天量 / 工具调用 / 活跃群）─────────────────────
def charts_messages(days: int = 14, chat: str = "") -> list[dict]:
    fb = _fmbot_req("GET", "/v1/admin/analytics/messages?" + urlencode({"days": days, "chat": chat or ""}))
    if isinstance(fb.get("daily"), list):
        return [{"date": d["date"], "total": d["total"], "bot": d["bot"], "human": d["human"]} for d in fb["daily"]]
    """按天统计聊天量：返回 [{date,total,bot,human}]，日期按本地时区，缺日补 0。"""
    days, since, dates = _day_window(days)
    sql = (
        "SELECT substr(datetime(substr(recorded_at,1,19), '+%d hours'),1,10) day, "
        "COUNT(*) total, SUM(CASE WHEN is_bot=1 THEN 1 ELSE 0 END) bot, "
        "SUM(CASE WHEN is_bot=0 THEN 1 ELSE 0 END) human "
        "FROM chat_log INDEXED BY ix_chat_log_recorded_at WHERE recorded_at >= ?" % LOCAL_OFFSET_HOURS
    )
    params: list[Any] = [since]
    if chat:
        sql += " AND CAST(chat_id AS TEXT) = ?"
        params.append(str(chat))
    sql += " GROUP BY day"
    buckets = {str(row.get("day") or ""): row for row in _query(sql, tuple(params))}
    out = []
    for date in dates:
        row = buckets.get(date) or {}
        out.append({
            "date": date,
            "total": int(row.get("total") or 0),
            "bot": int(row.get("bot") or 0),
            "human": int(row.get("human") or 0),
        })
    return out


def charts_tools(days: int = 14) -> list[dict]:
    fb = _fmbot_req("GET", "/v1/admin/tools?" + urlencode({"days": days}))
    if isinstance(fb.get("charts"), list):
        return [{"date": c["date"], "count": c["calls"]} for c in fb["charts"]]
    """按天统计工具调用次数：返回 [{date,count}]，缺日补 0。"""
    days, since, dates = _day_window(days)
    rows = _query(
        "SELECT substr(datetime(substr(occurred_at,1,19), '+%d hours'),1,10) day, COUNT(*) count "
        "FROM audit_log WHERE event_kind='tool_call_finished' "
        "AND substr(occurred_at,1,19) >= ? GROUP BY day" % LOCAL_OFFSET_HOURS,
        (since,),
    )
    buckets = {str(row.get("day") or ""): int(row.get("count") or 0) for row in rows}
    return [{"date": date, "count": buckets.get(date, 0)} for date in dates]


def top_groups(days: int = 30, limit: int = 15, domain: Any = None) -> list[dict]:
    fb = _fmbot_req("GET", "/v1/admin/analytics/groups?" + urlencode({"days": days, "limit": limit}))
    if isinstance(fb.get("items"), list):
        names = _group_names(domain)
        return [{
            "chat_id": str(it.get("chat_id") or ""),
            "name": _chat_label(str(it.get("chat_id") or ""), str(it.get("kind_key") or ""), names),
            "messages": int(it.get("total") or 0),
            "bot": int(it.get("bot") or 0),
            "human": int(it.get("human") or 0),
            "kind": str(it.get("kind_key") or ""),
            "last_at": _local_time(it.get("last_at")),
        } for it in fb["items"]]
    """最近 N 天消息量最多的会话：[{chat_id,name,messages,...}]。"""
    days, since, _ = _day_window(days)
    limit = _int_param(limit, 15, 1, 100)
    rows = _query(
        "SELECT CAST(chat_id AS TEXT) chat_id, MAX(kind_key) kind, COUNT(*) messages, "
        "SUM(CASE WHEN is_bot=1 THEN 1 ELSE 0 END) bot, "
        "SUM(CASE WHEN is_bot=0 THEN 1 ELSE 0 END) human, MAX(recorded_at) last_at "
        "FROM chat_log INDEXED BY ix_chat_log_recorded_at WHERE chat_id IS NOT NULL AND recorded_at >= ? "
        "GROUP BY chat_id ORDER BY messages DESC LIMIT ?",
        (since, limit),
    )
    names = _group_names(domain)
    out = []
    for row in rows:
        chat_id = str(row.get("chat_id") or "")
        kind = str(row.get("kind") or "")
        out.append({
            "chat_id": chat_id,
            "name": _chat_label(chat_id, kind, names),
            "messages": int(row.get("messages") or 0),
            "bot": int(row.get("bot") or 0),
            "human": int(row.get("human") or 0),
            "kind": kind,
            "last_at": _local_time(row.get("last_at")),
        })
    return out


_TOOL_CATALOG_CACHE: dict[str, Any] = {"at": 0.0, "days": 0, "rows": []}
_TOOL_CATALOG_LOCK = threading.Lock()


def tools_catalog(days: int = 0) -> list[dict]:
    """工具调用总览：[{name,calls,failures,last}]；days=0 表示全部历史（默认，带 30s 缓存）。"""
    days = _int_param(days, 0, 0, 90)
    now = time.time()
    with _TOOL_CATALOG_LOCK:
        if (
            days == int(_TOOL_CATALOG_CACHE.get("days") or 0)
            and _TOOL_CATALOG_CACHE.get("rows")
            and now - float(_TOOL_CATALOG_CACHE.get("at") or 0) < 30
        ):
            return list(_TOOL_CATALOG_CACHE["rows"])
    sql = "SELECT event_json, occurred_at FROM audit_log WHERE event_kind='tool_call_finished'"
    params: tuple = ()
    if days > 0:
        _, since, _ = _day_window(days)
        sql += " AND substr(occurred_at,1,19) >= ?"
        params = (since,)
    stats: dict[str, dict] = {}
    for row in _query(sql, params):
        try:
            payload = json.loads(str(row.get("event_json") or "{}"))
        except (TypeError, ValueError):
            continue
        if not isinstance(payload, dict):
            continue
        tool_call = payload.get("toolCall")
        name = str(
            payload.get("toolName")
            or (tool_call.get("name") if isinstance(tool_call, dict) else "")
            or "unknown"
        )
        state = str(payload.get("status") or "unknown")
        entry = stats.setdefault(name, {"name": name, "calls": 0, "failures": 0, "last": ""})
        entry["calls"] += 1
        if state != "ok":
            entry["failures"] += 1
        at = _local_time(row.get("occurred_at"))
        if at > str(entry["last"]):
            entry["last"] = at
    rows = sorted(stats.values(), key=lambda e: (-int(e["calls"]), str(e["name"])))
    with _TOOL_CATALOG_LOCK:
        _TOOL_CATALOG_CACHE.update({"at": now, "days": days, "rows": rows})
    return rows


# ── 触发方式（config.trigger RPC 优先，文件 / 集合兜底）────────────
TRIGGER_MODES: list[tuple[str, str]] = [
    ("prefix", "前缀（FM 空格）"),
    ("mention", "@提及"),
    ("reply", "回复消息"),
    ("name", "叫名字"),
    ("keyword", "关键词"),
    ("image", "图片"),
    ("file", "文件"),
    ("audio", "语音"),
    ("sticker", "贴纸"),
    ("all", "群内全部消息"),
]
_TRIGGER_MODE_ALIASES: dict[str, str] = {mode: mode for mode, _ in TRIGGER_MODES}
_TRIGGER_MODE_ALIASES.update({
    "前缀": "prefix", "fm空格": "prefix", "fm 空格": "prefix",
    "@": "mention", "@fm": "mention", "提及": "mention",
    "回复": "reply", "名字": "name", "叫名": "name",
    "关键词": "keyword", "图片": "image", "文件": "file",
    "语音": "audio", "贴纸": "sticker", "全部": "all", "全部群消息": "all",
})
_TRIGGER_FILE = os.path.join(RUNTIME, "trigger-config.json")


def _modes_catalog() -> list[dict]:
    return [{"id": mode, "label": label} for mode, label in TRIGGER_MODES]


def _canonical_mode(value: object) -> str | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    return _TRIGGER_MODE_ALIASES.get(raw.lower()) or _TRIGGER_MODE_ALIASES.get(raw)


def _trigger_scope(group_id: object) -> str:
    gid = str(group_id or "").strip()
    if not gid:
        raise ApiError("缺少 group_id（QQ 群号）")
    # 已带平台前缀（如 "qq:20001"）时原样使用；matrix 的房间 id 自带冒号。
    return gid if ":" in gid else "qq:" + gid


def _scope_group_id(scope: str) -> str:
    return scope.split(":", 1)[1] if ":" in scope else scope


def _write_json_atomic(path: str, payload: object) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    temporary = path + ".tmp"
    with open(temporary, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False)
    os.replace(temporary, path)


def _trigger_file_all() -> dict[str, Any] | None:
    raw = _read(_TRIGGER_FILE)
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _trigger_items_from_rpc(rpc: Callable[..., Any] | None) -> tuple[list[dict] | None, str, str]:
    """返回 (原始配置列表, 数据来源, 错误说明)。"""
    if not callable(rpc):
        return None, "", "未注入 RPC 客户端"
    try:
        result = rpc("config.trigger", {"action": "list"})
    except Exception as exc:  # noqa: BLE001
        return None, "", str(exc)
    if not isinstance(result, dict) or not result.get("ok"):
        error = result.get("error") if isinstance(result, dict) else ""
        return None, "", str(error or "RPC 返回失败")
    data = result.get("data")
    if not isinstance(data, list):
        return None, "", "RPC 返回结构异常"
    items = []
    for item in data:
        if not isinstance(item, dict):
            continue
        items.append({"scope": str(item.get("scope") or ""), "config": item.get("config")})
    return items, "rpc:config.trigger", ""


def triggers_get(group_id: object, rpc: Callable[..., Any] | None, collections: Any = None) -> dict:
    """读取触发方式配置。优先 config.trigger RPC；不可用时退回 trigger-config.json / 后台集合。"""
    scope = _trigger_scope(group_id) if str(group_id or "").strip() else ""
    items, source, error = _trigger_items_from_rpc(rpc)
    if items is None:
        file_data = _trigger_file_all()
        if file_data is not None:
            items = [{"scope": str(key), "config": value} for key, value in file_data.items()]
            source = "file:" + _TRIGGER_FILE
            error = ""
    if items is None and callable(collections):
        raw_collection = collections() or {}
        values = raw_collection.values() if isinstance(raw_collection, dict) else raw_collection
        items = [
            {"scope": str(item.get("scope") or item.get("id") or ""), "config": item.get("config") or item}
            for item in values
            if isinstance(item, dict)
        ]
        source = "collections:/api/collections/triggers"
        error = ""
    if items is None:
        items = []
        source = "unavailable"
    normalized = []
    for item in items:
        item_scope = str(item.get("scope") or "")
        config = item.get("config") if isinstance(item.get("config"), dict) else {}
        modes = [str(mode) for mode in (config.get("modes") or [])]
        keywords = [str(word) for word in (config.get("keywords") or [])]
        normalized.append({
            "scope": item_scope,
            "group_id": _scope_group_id(item_scope),
            "modes": modes,
            "keywords": keywords,
        })
    if scope:
        match = next((item for item in normalized if item["scope"] == scope), None)
        return {
            "source": source,
            "group_id": _scope_group_id(scope),
            "scope": scope,
            "exists": match is not None,
            "config": {"modes": match["modes"], "keywords": match["keywords"]} if match else None,
            "modes_catalog": _modes_catalog(),
            "total_configured": len(normalized),
            "note": error,
        }
    normalized.sort(key=lambda item: item["group_id"])
    return {
        "source": source,
        "count": len(normalized),
        "groups": normalized,
        "modes_catalog": _modes_catalog(),
        "note": error,
    }


def triggers_set(
    group_id: object,
    modes: object,
    keywords: object,
    rpc: Callable[..., Any] | None,
) -> dict:
    """写入触发方式。先探测 RPC；不可用时写 trigger-config.json（机器人的真实配置源）。"""
    scope = _trigger_scope(group_id)
    raw_modes = modes if isinstance(modes, list) else []
    parsed: list[str] = []
    unknown: list[str] = []
    for mode in raw_modes:
        canonical = _canonical_mode(mode)
        if canonical is None:
            unknown.append(str(mode))
        elif canonical not in parsed:
            parsed.append(canonical)
    if unknown:
        raise ApiError("不支持的触发方式：" + "、".join(unknown) + "；可用：prefix/mention/reply/name/keyword/image/file/audio/sticker/all")
    if keywords is not None and not isinstance(keywords, list):
        raise ApiError("keywords 必须是字符串数组")
    action = "set" if parsed else "clear"
    current_items, _, current_error = _trigger_items_from_rpc(rpc)
    if isinstance(keywords, list):
        clean_keywords = [str(word).strip() for word in keywords if str(word).strip()]
    else:
        clean_keywords = []
        if current_items:
            match = next((item for item in current_items if item.get("scope") == scope), None)
            config = (match or {}).get("config") if isinstance(match, dict) else None
            if isinstance(config, dict):
                clean_keywords = [str(word) for word in (config.get("keywords") or [])]
    rpc_error = ""
    if callable(rpc):
        params: dict[str, Any] = {"action": action, "scope": scope}
        if action == "set":
            params["modes"] = parsed
            params["keywords"] = clean_keywords
        try:
            result = rpc("config.trigger", params)
        except Exception as exc:  # noqa: BLE001
            result = {"ok": False, "error": str(exc)}
        if isinstance(result, dict) and result.get("ok"):
            try:
                readback = rpc("config.trigger", {"action": "get", "scope": scope})
            except Exception:  # noqa: BLE001
                readback = {"ok": False}
            data = readback.get("data") if isinstance(readback, dict) and readback.get("ok") else {}
            config = data.get("config") if isinstance(data, dict) else None
            verified = bool(readback.get("ok")) if isinstance(readback, dict) else False
            if action == "clear":
                verified = verified and not config
            return {
                "source": "rpc:config.trigger",
                "scope": scope,
                "group_id": _scope_group_id(scope),
                "action": action,
                "saved": True,
                "applied": bool((result.get("data") or {}).get("applied", True)),
                "verified": verified,
                "config": config if isinstance(config, dict) else None,
                "modes_catalog": _modes_catalog(),
            }
        rpc_error = str(result.get("error") or "") if isinstance(result, dict) else ""
    # 兜底：直接改机器人读取的 trigger-config.json（原子替换）。
    file_data = _trigger_file_all()
    if file_data is None:
        raise ApiError("写回触发配置失败（RPC 与配置文件都不可用）：" + (rpc_error or current_error or "未知错误"), 502)
    if action == "clear":
        file_data.pop(scope, None)
        new_config = None
    else:
        new_config = {"keywords": clean_keywords, "modes": parsed}
        file_data[scope] = new_config
    _write_json_atomic(_TRIGGER_FILE, file_data)
    readback_data = _trigger_file_all() or {}
    stored = readback_data.get(scope)
    verified = (stored == new_config) if action == "set" else (scope not in readback_data)
    return {
        "source": "file:" + _TRIGGER_FILE,
        "fallback": True,
        "fallback_reason": rpc_error or current_error or "RPC 不可用",
        "scope": scope,
        "group_id": _scope_group_id(scope),
        "action": action,
        "saved": True,
        "applied": None,
        "verified": verified,
        "config": stored if isinstance(stored, dict) else None,
        "modes_catalog": _modes_catalog(),
    }


# ── 人设（config.persona RPC 优先，memory 文件兜底读）────────────
PERSONA_SCOPES: list[dict] = [
    {"scope": "group_default", "label": "默认群人设", "needs_id": False},
    {"scope": "private_default", "label": "默认私聊人设", "needs_id": False},
    {"scope": "group", "label": "指定群", "needs_id": True},
    {"scope": "private", "label": "指定用户私聊", "needs_id": True},
    {"scope": "member", "label": "成员风格", "needs_id": True},
]
_PERSONA_DIRS = {"group": "group_persona", "private": "private_persona", "member": "member_style"}


def _persona_target(scope: object, ident: object) -> tuple[str, str]:
    raw = str(scope or "").strip().lower()
    ident = str(ident or "").strip()
    if raw in ("", "group_default"):
        return "group_default", ""
    if raw == "private_default":
        return "private_default", ""
    kind, _, sub = raw.partition(":")
    if kind in _PERSONA_DIRS:
        target = sub.strip() or ident
        if not target:
            raise ApiError(f"scope={kind} 需要提供 id（群号 / QQ 号）")
        if kind == "group" and not target.isdigit():
            raise ApiError("group scope 的 id 必须是数字群号")
        return kind, target
    raise ApiError("scope 只支持 group_default / private_default / group:<群号> / private:<QQ> / member:<QQ>")


def _persona_file_path(kind: str, ident: str) -> str:
    if kind == "group_default":
        return os.path.join(RUNTIME, "memory", "qq", "group_persona", "_default.md")
    if kind == "private_default":
        return os.path.join(RUNTIME, "memory", "qq", "private_persona", "_default.md")
    return os.path.join(RUNTIME, "memory", "qq", _PERSONA_DIRS[kind], ident + ".md")


def _persona_rpc_scope(kind: str, ident: str) -> str:
    return kind + (":" + ident if ident else "")


def _persona_rpc_params(action: str, kind: str, ident: str, content: str | None = None) -> dict:
    params: dict[str, Any] = {"action": action, "scope": kind}
    if ident:
        params["id"] = ident
    if content is not None:
        params["content"] = content
    return params


def _persona_groups(domain: Any) -> list[dict]:
    names = _group_names(domain)
    return [
        {"group_id": gid, "name": name}
        for gid, name in sorted(names.items(), key=lambda pair: pair[1])
    ]


def persona_read(scope: object, ident: object, rpc: Callable[..., Any] | None, domain: Any = None) -> dict:
    kind, target_id = _persona_target(scope, ident)
    rpc_scope = _persona_rpc_scope(kind, target_id)
    error = ""
    if callable(rpc):
        try:
            result = rpc("config.persona", _persona_rpc_params("get", kind, target_id))
        except Exception as exc:  # noqa: BLE001
            result = {"ok": False, "error": str(exc)}
        if isinstance(result, dict) and result.get("ok"):
            data = result.get("data") if isinstance(result.get("data"), dict) else {}
            content = str(data.get("content") or "")
            return {
                "source": "rpc:config.persona",
                "scope": rpc_scope,
                "scope_kind": kind,
                "id": target_id,
                "exists": bool(data.get("saved")),
                "content": content,
                "length": len(content),
                "saved": bool(data.get("saved")),
                "applied": bool(data.get("applied")),
                "scopes": PERSONA_SCOPES,
                "groups": _persona_groups(domain),
                "note": "",
            }
        error = str(result.get("error") or "") if isinstance(result, dict) else ""
    path = _persona_file_path(kind, target_id)
    if os.path.isfile(path):
        content = _read(path)
        return {
            "source": "file:" + path,
            "scope": rpc_scope,
            "scope_kind": kind,
            "id": target_id,
            "exists": bool(content.strip()),
            "content": content,
            "length": len(content),
            "saved": True,
            "applied": None,
            "scopes": PERSONA_SCOPES,
            "groups": _persona_groups(domain),
            "note": "RPC 不可用，已从 memory 文件读取：" + (error or "未知原因"),
        }
    raise ApiError("读取人设失败：" + (error or "RPC 与 memory 文件都不可用"), 502)


def persona_write(
    scope: object,
    ident: object,
    text: object,
    action: object,
    rpc: Callable[..., Any] | None,
) -> dict:
    kind, target_id = _persona_target(scope, ident)
    rpc_scope = _persona_rpc_scope(kind, target_id)
    requested = str(action or "").strip().lower()
    content = str(text or "")
    if requested == "clear":
        write_action = "clear"
        rpc_action = "clear"
        content = ""
    else:
        write_action = "set"
        rpc_action = "set"
        if not content.strip():
            raise ApiError("人设内容不能为空（清空请传 action=clear）")
        if len(content) > 1000:
            raise ApiError(f"人设内容超过机器人 1000 字上限（当前 {len(content)} 字）")
    if not callable(rpc):
        rpc = lambda *a, **k: {"ok": False, "error": "RPC 未启用"}
    try:
        result = rpc("config.persona", _persona_rpc_params(rpc_action, kind, target_id, content if rpc_action == "set" else None))
    except Exception as exc:  # noqa: BLE001
        result = {"ok": False, "error": str(exc)}
    if not isinstance(result, dict) or not result.get("ok"):
        # 旧 RPC 已下线：直接写 memory 文件，fmbot 每轮现读人设文件
        path = _persona_file_path(kind, target_id)
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(content)
        except OSError as exc:
            raise ApiError("写回人设失败：" + str(exc), 502)
        return {"source": "file:" + path, "scope": rpc_scope, "scope_kind": kind, "id": target_id,
                "action": write_action, "saved": True, "applied": True,
                "verified": _read(path) == content, "content": content,
                "length": len(content), "scopes": PERSONA_SCOPES}
    try:
        readback = rpc("config.persona", _persona_rpc_params("get", kind, target_id))
    except Exception:  # noqa: BLE001
        readback = {"ok": False}
    data = readback.get("data") if isinstance(readback, dict) and readback.get("ok") else {}
    current = str(data.get("content") or "") if isinstance(data, dict) else ""
    verified = bool(readback.get("ok")) if isinstance(readback, dict) else False
    verified = verified and ((current == content) if write_action == "set" else not current)
    return {
        "source": "rpc:config.persona",
        "scope": rpc_scope,
        "scope_kind": kind,
        "id": target_id,
        "action": write_action,
        "saved": True,
        "applied": bool((result.get("data") or {}).get("applied", True)),
        "verified": verified,
        "content": current,
        "length": len(current),
        "scopes": PERSONA_SCOPES,
    }


# ── 定时消息（scheduled_messages，只读列表 + 受控取消）────────────
def _scheduled_preview(raw: object) -> str:
    text = str(raw or "")
    try:
        payload = json.loads(text)
    except (TypeError, ValueError):
        return text[:200]
    if isinstance(payload, dict):
        for key in ("prompt", "text", "content", "message"):
            value = payload.get(key)
            if isinstance(value, str) and value.strip():
                return value[:200]
        original = payload.get("original_message")
        if isinstance(original, dict):
            for key in ("text", "prompt"):
                value = original.get(key)
                if isinstance(value, str) and value.strip():
                    return value[:200]
    return text[:200]


def scheduled_list(
    limit: object = 50,
    offset: object = 0,
    chat: object = "",
    sender: object = "",
    q: object = "",
    future_only: bool = False,
) -> dict:
    limit = _int_param(limit, 50, 1, 300)
    offset = _int_param(offset, 0, 0, 100000)
    where = " WHERE 1=1"
    params: list[Any] = []
    if chat:
        where += " AND CAST(chat_id AS TEXT) = ?"
        params.append(str(chat).strip())
    if sender:
        where += " AND (sender_id = ? OR sender_username LIKE ?)"
        params.extend([str(sender).strip(), "%" + str(sender).strip() + "%"])
    if q:
        where += " AND message_json LIKE ?"
        params.append("%" + str(q).strip() + "%")
    if future_only:
        where += " AND due_at_unix_seconds > ?"
        params.append(int(time.time()))
    total_row = _query("SELECT COUNT(*) n FROM scheduled_messages" + where, tuple(params))
    rows = _query(
        "SELECT id, due_at_unix_seconds, platform_key, CAST(chat_id AS TEXT) chat_id, sender_id, "
        "sender_username, message_json FROM scheduled_messages" + where
        + " ORDER BY due_at_unix_seconds ASC, id ASC LIMIT ? OFFSET ?",
        tuple(params + [limit, offset]),
    )
    now = time.time()
    out = []
    for row in rows:
        due = int(row.get("due_at_unix_seconds") or 0)
        try:
            due_text = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(due)) if due else ""
        except (OverflowError, OSError, ValueError):
            due_text = str(due)
        out.append({
            "id": int(row.get("id") or 0),
            "due_at": due_text,
            "due_at_unix": due,
            "remaining_seconds": max(0, due - int(now)),
            "due": due > now,
            "platform": str(row.get("platform_key") or ""),
            "chat_id": str(row.get("chat_id") or ""),
            "sender_id": str(row.get("sender_id") or ""),
            "sender_username": str(row.get("sender_username") or ""),
            "preview": _scheduled_preview(row.get("message_json")),
        })
    return {
        "rows": out,
        "total": int((total_row[0].get("n") if total_row else 0) or 0),
        "limit": limit,
        "offset": offset,
        "now": int(now),
    }


def _bot_db_rw() -> sqlite3.Connection:
    connection = sqlite3.connect(BOT_DB, timeout=8)
    connection.execute("PRAGMA busy_timeout=8000")
    return connection


def scheduled_cancel(row_id: object) -> dict:
    """取消一条待发定时消息。

    scheduled_messages 表结构里没有 canceled 字段（只有 due_at/message_json），
    机器人侧到期发送后也是直接 DELETE 该行；所以「取消」= 带条件地删除单行，
    并返回被删行快照作为审计证据。绝不改 message_json / due_at 去耍花招。
    """
    try:
        schedule_id = int(row_id)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        raise ApiError("id 必须是整数（scheduled_messages.id）")
    if schedule_id <= 0:
        raise ApiError("id 必须是正整数")
    connection = _bot_db_rw()
    try:
        connection.row_factory = sqlite3.Row
        row = connection.execute(
            "SELECT id, due_at_unix_seconds, platform_key, chat_id, sender_id, sender_username, message_json "
            "FROM scheduled_messages WHERE id = ?",
            (schedule_id,),
        ).fetchone()
        if row is None:
            raise ApiError("定时消息不存在（可能已被机器人发送或已取消）", 404)
        snapshot = {key: row[key] for key in row.keys()}
        snapshot["message_json"] = str(snapshot.get("message_json") or "")[:400]
        cursor = connection.execute("DELETE FROM scheduled_messages WHERE id = ?", (schedule_id,))
        connection.commit()
        deleted = int(cursor.rowcount or 0)
        left = int(connection.execute(
            "SELECT COUNT(*) FROM scheduled_messages WHERE id = ?", (schedule_id,)
        ).fetchone()[0])
    finally:
        connection.close()
    if left != 0:
        raise ApiError("取消未生效：该行仍存在，请重试", 500)
    if deleted != 1:
        raise ApiError("该定时消息在取消瞬间已被机器人发送或删除", 404)
    return {
        "id": schedule_id,
        "cancelled": True,
        "deleted": deleted,
        "mode": "delete_row",
        "table": "scheduled_messages",
        "row": snapshot,
        "note": "该表没有 canceled 字段；取消=删除待发行（机器人到期发送后同样删除该行）。",
    }


# ── 成员档案 ──────────────────────────────────────────────
def member_profile(user_id: object, domain: Any = None) -> dict:
    uid = str(user_id or "").strip()
    if not uid:
        raise ApiError("缺少成员 id（QQ 号）")
    alias_rows = _query(
        "SELECT sender_username, COUNT(*) n FROM chat_log "
        "WHERE sender_id = ? AND is_bot = 0 AND sender_username IS NOT NULL AND sender_username <> '' "
        "GROUP BY sender_username ORDER BY n DESC",
        (uid,),
    )
    aliases = [str(row.get("sender_username")) for row in alias_rows]
    totals = _query(
        "SELECT COUNT(*) n, MIN(recorded_at) first_at, MAX(recorded_at) last_at "
        "FROM chat_log WHERE sender_id = ? AND is_bot = 0",
        (uid,),
    )
    total_row = totals[0] if totals else {}
    messages = int(total_row.get("n") or 0)
    group_rows = _query(
        "SELECT CAST(chat_id AS TEXT) chat_id, MAX(kind_key) kind, COUNT(*) n, MAX(recorded_at) last_at "
        "FROM chat_log WHERE sender_id = ? AND is_bot = 0 GROUP BY chat_id ORDER BY n DESC",
        (uid,),
    )
    names = _group_names(domain)
    kinds: dict[str, str] = {}
    per_group = []
    for row in group_rows:
        chat_id = str(row.get("chat_id") or "")
        kind = str(row.get("kind") or "")
        kinds[chat_id] = kind
        per_group.append({
            "chat_id": chat_id,
            "name": _chat_label(chat_id, kind, names),
            "kind": kind,
            "messages": int(row.get("n") or 0),
            "last_at": _local_time(row.get("last_at")),
        })
    recent_rows = _query(
        "SELECT CAST(chat_id AS TEXT) chat_id, body_text, image_urls, recorded_at "
        "FROM chat_log WHERE sender_id = ? AND is_bot = 0 ORDER BY id DESC LIMIT 20",
        (uid,),
    )
    recent = []
    for row in recent_rows:
        chat_id = str(row.get("chat_id") or "")
        images = str(row.get("image_urls") or "")
        recent.append({
            "chat_id": chat_id,
            "name": _chat_label(chat_id, kinds.get(chat_id, ""), names),
            "text": str(row.get("body_text") or "")[:300],
            "images": images.count("media:") + images.count("http"),
            "at": _local_time(row.get("recorded_at")),
        })
    # B组：发言趋势（近30天按日，UTC 日期与 chat_log recorded_at 口径一致）+ 各群占比
    trend_rows = _query(
        "SELECT substr(recorded_at,1,10) AS day, COUNT(*) n FROM chat_log "
        "WHERE sender_id = ? AND is_bot = 0 AND recorded_at >= date('now','-29 days') "
        "GROUP BY day ORDER BY day",
        (uid,),
    )
    trend_map = {str(r.get("day")): int(r.get("n") or 0) for r in trend_rows}
    import datetime as _dt
    _today = _dt.datetime.now(_dt.timezone.utc).date()
    trend = []
    for _i in range(29, -1, -1):
        _d = (_today - _dt.timedelta(days=_i)).isoformat()
        trend.append({"date": _d, "messages": trend_map.get(_d, 0)})
    for _pg in per_group:
        _pg["share"] = round(_pg["messages"] * 100.0 / messages, 1) if messages else 0.0
    if not messages and not aliases:
        raise ApiError("没有该成员（" + uid + "）的聊天记录", 404)
    return {
        "user_id": uid,
        "aliases": aliases,
        "messages": messages,
        "first_seen": _local_time(total_row.get("first_at")),
        "last_seen": _local_time(total_row.get("last_at")),
        "per_group": per_group,
        "group_count": len([g for g in per_group if g.get("kind") == "ChatGroup"]) or len(per_group),
        "trend": trend,
        "trend_7d": sum(t["messages"] for t in trend[-7:]),
        "trend_30d": sum(t["messages"] for t in trend),
        "peak_day": max(trend, key=lambda t: t["messages"]) if trend else None,
        "recent": recent,
        "groups_named": len(names),
    }


# ── 部署面板：走宿主机 ops-agent 队列（fm-admin 容器没有 docker socket）──
OPS_BASE = os.environ.get("FM_OPS_BASE", "/data").rstrip("/") or "/data"
OPS_QUEUE = os.path.join(OPS_BASE, "ops-queue")
OPS_RESULTS = os.path.join(OPS_BASE, "ops-results")
OPS_STATE = os.path.join(OPS_BASE, "ops-agent-state.json")
# 心跳多久没更新算离线（QA/Lead：统一阈值 90s）
OPS_AGENT_ONLINE_TTL = int(os.environ.get("FM_OPS_AGENT_TTL", "90") or 90)
# 白名单 op 必须与宿主机 ops_agent.py 的 ALLOWED_OPS 保持一致（v3 扩展 + v4 运维增强）。
OPS_ALLOWED = ("images", "inspect", "restart", "images_detail", "logs", "metrics",
               "cron", "rollback", "backup_domain",
               # v4 新增：stats（多容器 docker stats 快照）/ cron_list（只读）/
               #          cron_set（写入未实现，代理返回 501）/ config_backup（config.toml 备份）
               "stats", "cron_list", "cron_set", "config_backup")
# images 采集在 208 个 30GB 级镜像的机器上要 ~17s，所以后台线程缓存快照、别让 HTTP 等它。
_OPS_SNAPSHOT: dict[str, Any] = {"data": None, "at": 0.0, "images_at": 0.0, "running_at": 0.0}
_OPS_SNAPSHOT_LOCK = threading.Lock()
_OPS_WAKE = threading.Event()
_OPS_WORKER_LOCK = threading.Lock()
_OPS_WORKER_STARTED = False
_OPS_IMAGES_TTL = 120.0
_OPS_RUNNING_TTL = 20.0
_OPS_FIRST_WAIT = 26.0


def _ops_agent_state() -> dict:
    """读 ops-agent 心跳文件，判断宿主机代理是否在跑。

    2026-11-15（QA/Lead 反馈「误报离线」）：统一 state schema 并兼容旧字段名。
    新 schema（ops_agent >= 2.1.2 写入）：
        started_at / started_at_text        进程启动时间（epoch 秒 + 本地文本）
        updated_at / updated_at_text        最近一次心跳写入时间
        heartbeat(bool)                     是否由独立心跳线程写入
        scans / processed_total / mode ...
    旧字段（last_scan / last_scan_text / ts / heartbeat_at）继续兼容读取。
    在线判定：心跳年龄 < OPS_AGENT_ONLINE_TTL（默认 90s）。
    """
    now = time.time()
    for path in (OPS_STATE, os.path.join(OPS_RESULTS, "agent-state.json")):
        if not os.path.isfile(path):
            continue
        try:
            data = json.loads(_read(path))
        except (TypeError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        updated = 0.0
        for key in ("updated_at", "last_scan", "heartbeat_at", "ts"):
            try:
                value = float(data.get(key) or 0)
            except (TypeError, ValueError):
                value = 0.0
            if value > 0:
                updated = value
                break
        age = now - updated if updated else None
        data["updated_at"] = updated or None
        if not data.get("updated_at_text") and updated:
            data["updated_at_text"] = _local_time(
                time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(updated)))
        try:
            data["started_at"] = float(data.get("started_at") or 0) or None
        except (TypeError, ValueError):
            data["started_at"] = None
        if not data.get("started_at_text") and data.get("started_at"):
            data["started_at_text"] = _local_time(
                time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(data["started_at"])))
        data["last_scan"] = updated or None
        data["last_scan_text"] = data.get("last_scan_text") or data.get("updated_at_text") or ""
        data["online"] = bool(age is not None and age < OPS_AGENT_ONLINE_TTL)
        data["age_seconds"] = round(age, 1) if age is not None else None
        data["online_ttl_seconds"] = OPS_AGENT_ONLINE_TTL
        data["heartbeat_path"] = path
        data["schema_version"] = 2
        data["schema_fields"] = {
            "has_updated_at": bool(updated),
            "has_started_at": bool(data.get("started_at")),
            "has_version": bool(data.get("version")),
        }
        return data
    return {"online": False, "age_seconds": None, "heartbeat_path": OPS_STATE,
            "updated_at": None, "started_at": None, "schema_version": 2,
            "online_ttl_seconds": OPS_AGENT_ONLINE_TTL,
            "note": "未找到 ops-agent 心跳文件（宿主机代理未安装/未运行）"}


def _ops_enqueue(op: object, target: object = "", params: object = None) -> str:
    """入队一个白名单运维请求（params 只允许简单标量，防止队列注入）。"""
    op_text = str(op or "").strip().lower()
    target_text = str(target or "").strip().lower()
    if op_text not in OPS_ALLOWED:
        raise ApiError("不允许的运维操作：%s（白名单：%s）"
                       % (op_text or "(空)", " / ".join(OPS_ALLOWED)), 400)
    if op_text == "restart" and target_text != "bot":
        raise ApiError("restart 只允许 target=bot", 400)
    clean_params: dict[str, Any] = {}
    if isinstance(params, dict):
        for key, value in params.items():
            key_text = str(key).strip()[:40]
            if not re.fullmatch(r"[0-9A-Za-z_.-]{1,40}", key_text):
                raise ApiError("运维参数名非法：" + key_text, 400)
            if isinstance(value, bool):
                clean_params[key_text] = value
            elif isinstance(value, (int, float)):
                clean_params[key_text] = value
            elif isinstance(value, str):
                if len(value) > 200 or "\x00" in value or "\n" in value or "\r" in value:
                    raise ApiError("运维参数值非法：" + key_text, 400)
                clean_params[key_text] = value
            elif value is None:
                continue
            else:
                raise ApiError("运维参数类型不支持：" + key_text, 400)
    request_id = f"{int(time.time() * 1000)}-{secrets.token_hex(4)}"
    payload = {
        "id": request_id,
        "op": op_text,
        "target": target_text,
        "params": clean_params,
        "created_at": time.time(),
        "requested_by": "fm-admin",
    }
    try:
        _write_json_atomic(os.path.join(OPS_QUEUE, request_id + ".json"), payload)
    except OSError as exc:
        raise ApiError("无法写入运维队列 " + OPS_QUEUE + "：" + str(exc), 503)
    return request_id


def _ops_result(request_id: object) -> dict | None:
    rid = str(request_id or "").strip()
    if not rid or not re.fullmatch(r"[0-9A-Za-z._-]+", rid):
        return None
    path = os.path.join(OPS_RESULTS, rid + ".json")
    if not os.path.isfile(path):
        return None
    try:
        data = json.loads(_read(path))
    except (TypeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _ops_wait(request_ids: list[str], timeout: float = 8.0) -> dict[str, dict | None]:
    deadline = time.time() + max(0.5, float(timeout))
    pending = list(request_ids)
    found: dict[str, dict | None] = {}
    while pending and time.time() < deadline:
        for request_id in list(pending):
            result = _ops_result(request_id)
            if result is not None:
                found[request_id] = result
                pending.remove(request_id)
        if pending:
            time.sleep(0.15)
    for request_id in pending:
        found[request_id] = None
    return found


def _ops_prune_results(max_age_seconds: int = 7200) -> None:
    try:
        names = os.listdir(OPS_RESULTS)
    except OSError:
        return
    cutoff = time.time() - max_age_seconds
    for name in names:
        if not name.endswith(".json") or name == "agent-state.json":
            continue
        path = os.path.join(OPS_RESULTS, name)
        try:
            if os.path.getmtime(path) < cutoff:
                os.unlink(path)
        except OSError:
            continue


def _ops_sample(timeout: float = 45.0) -> dict | None:
    """向宿主机代理要一轮 images/inspect，只补过期的部分，返回合并后的快照。"""
    agent = _ops_agent_state()
    if not agent.get("online"):
        return None
    now = time.time()
    with _OPS_SNAPSHOT_LOCK:
        snapshot = dict(_OPS_SNAPSHOT.get("data") or {})
        images_at = float(_OPS_SNAPSHOT.get("images_at") or 0.0)
        running_at = float(_OPS_SNAPSHOT.get("running_at") or 0.0)
    images = list(snapshot.get("images") or [])
    running = dict(snapshot.get("running") or {})
    ops: list[str] = []
    if not images or now - images_at > _OPS_IMAGES_TTL:
        ops.append("images")
    if not running or now - running_at > _OPS_RUNNING_TTL:
        ops.append("inspect")
    if not ops:
        return snapshot or None
    _ops_prune_results()
    requests: dict[str, str] = {}
    for op in ops:
        requests[op] = _ops_enqueue(op)
    started = time.time()
    results = _ops_wait(list(requests.values()), timeout=timeout)
    missing: list[str] = []
    for op, request_id in requests.items():
        result = results.get(request_id)
        if not result or not result.get("ok"):
            missing.append(op)
            continue
        payload = result.get("result") if isinstance(result.get("result"), dict) else {}
        if op == "images":
            images = payload.get("images") or []
            images_at = time.time()
        elif op == "inspect":
            running = payload.get("container") or {}
            running_at = time.time()
    data = {
        "source": "host-ops-agent",
        "agent_online": True,
        "agent": agent,
        "images": images,
        "running": running,
        "requests": requests,
        "missing": missing,
        "elapsed_ms": round((time.time() - started) * 1000),
        "checked_at": time.time(),
        "images_age_seconds": round(time.time() - images_at, 1) if images_at else None,
        "running_age_seconds": round(time.time() - running_at, 1) if running_at else None,
        "note": "" if not missing else "部分运维请求尚未完成（" + "、".join(missing) + "），后台会自动重试。",
    }
    with _OPS_SNAPSHOT_LOCK:
        _OPS_SNAPSHOT["data"] = data
        _OPS_SNAPSHOT["at"] = time.time()
        if images_at:
            _OPS_SNAPSHOT["images_at"] = images_at
        if running_at:
            _OPS_SNAPSHOT["running_at"] = running_at
    return data


def _ops_worker_loop() -> None:
    while True:
        try:
            _ops_sample(timeout=45.0)
        except Exception:  # noqa: BLE001  后台线程不能死
            pass
        _OPS_WAKE.wait(12.0)
        _OPS_WAKE.clear()


def _ensure_ops_worker() -> None:
    global _OPS_WORKER_STARTED
    with _OPS_WORKER_LOCK:
        if _OPS_WORKER_STARTED:
            return
        _OPS_WORKER_STARTED = True
        thread = threading.Thread(target=_ops_worker_loop, name="fm-ops-snapshot", daemon=True)
        thread.start()


def _snapshot_response(snapshot: dict) -> dict:
    data = dict(snapshot)
    with _OPS_SNAPSHOT_LOCK:
        at = float(_OPS_SNAPSHOT.get("at") or 0.0)
    data["stale_seconds"] = round(time.time() - at, 1) if at else None
    data["sampling"] = False
    return data


def deploy_status(request_id: object = "", force: bool = False) -> dict:
    """GET /api/v2/deploy/status：读宿主机代理的镜像/容器状态。

    宿主机 docker images 全量枚举要 ~17s，所以由后台线程缓存快照；首次请求最多等
    ~26s 拿第一份快照，之后立刻返回缓存（带 stale_seconds / sampling 字段）。
    """
    request_id = str(request_id or "").strip()
    if request_id:
        result = _ops_result(request_id)
        return {"request_id": request_id, "done": result is not None, "result": result}
    agent = _ops_agent_state()
    if not agent.get("online"):
        return {
            "source": "host-ops-agent",
            "agent_online": False,
            "agent": agent,
            "images": [],
            "running": {},
            "requests": {},
            "missing": ["images", "inspect"],
            "sampling": False,
            "note": "宿主机运维代理离线（心跳超时），无法读取 docker 状态。",
            "checked_at": time.time(),
        }
    _ensure_ops_worker()
    marker = time.time()
    if force:
        with _OPS_SNAPSHOT_LOCK:
            _OPS_SNAPSHOT["images_at"] = 0.0
            _OPS_SNAPSHOT["running_at"] = 0.0
        _OPS_WAKE.set()
    with _OPS_SNAPSHOT_LOCK:
        early = _OPS_SNAPSHOT.get("data")
    deadline = time.time() + (_OPS_FIRST_WAIT if (force or not early) else 1.0)
    while time.time() < deadline:
        with _OPS_SNAPSHOT_LOCK:
            snapshot = _OPS_SNAPSHOT.get("data")
            snapshot_at = float(_OPS_SNAPSHOT.get("at") or 0.0)
        if snapshot and (not force or snapshot_at >= marker):
            return _snapshot_response(snapshot)
        time.sleep(0.2)
    with _OPS_SNAPSHOT_LOCK:
        snapshot = _OPS_SNAPSHOT.get("data")
    if snapshot and not force:
        return _snapshot_response(snapshot)
    _OPS_WAKE.set()
    return {
        "source": "host-ops-agent",
        "agent_online": True,
        "agent": agent,
        "images": [],
        "running": {},
        "requests": {},
        "missing": ["images", "inspect"],
        "sampling": True,
        "note": "宿主机代理正在首次采集（镜像列表约 20 秒），请稍后重试本接口。",
        "checked_at": time.time(),
    }


def deploy_act(action: object, target: object = "bot") -> dict:
    """POST /api/v2/deploy/act：入队并立即返回 request_id（结果用 status?request_id= 轮询）。"""
    action_text = str(action or "").strip().lower()
    target_text = str(target or "bot").strip().lower() or "bot"
    if action_text == "list":
        ops = ("images", "inspect")
    elif action_text == "restart":
        ops = ("restart",)
        if target_text != "bot":
            raise ApiError("restart 只允许 target=bot", 400)
    else:
        raise ApiError("不支持的 action：" + (action_text or "(空)") + "（可用 list / restart）", 400)
    agent = _ops_agent_state()
    requests = {op: _ops_enqueue(op, "bot" if op == "restart" else "") for op in ops}
    if action_text == "restart":
        with _OPS_SNAPSHOT_LOCK:
            _OPS_SNAPSHOT["running_at"] = 0.0
        _OPS_WAKE.set()
    return {
        "action": action_text,
        "target": "bot" if action_text == "restart" else target_text,
        "queued": True,
        "requests": requests,
        "request_id": requests[ops[0]],
        "agent_online": bool(agent.get("online")),
        "flow": "GET /api/v2/deploy/status?request_id=<request_id> 轮询结果；list 的 images/inspect 结果也可直接看 /api/v2/deploy/status",
    }


# ── 操作台：可执行的动作（白名单）────────────────────────
ACTIONS = [
    {"name": "humanlike_set", "label": "设置拟人模式会话", "params": "scopes: [qq:group:<id>, ...]", "desc": "全量覆盖：只有列表里的会话开着拟人模式"},
    {"name": "proactive_set", "label": "设置某会话主动发言上限", "params": "scope, limit", "desc": "改 proactive.txt 里该会话的每日上限"},
    {"name": "send_message", "label": "以 FM 身份发一条消息", "params": "chat_id, text", "desc": "直接调用后台的发消息接口"},
]


def action_catalog() -> dict:
    return {"actions": ACTIONS}


def run_action(name: str, payload: dict, send_message) -> dict:
    if name == "humanlike_set":
        scopes = payload.get("scopes") if isinstance(payload.get("scopes"), list) else []
        return {"ok": True, "result": humanlike_set_scopes(scopes)}
    if name == "proactive_set":
        scope = str(payload.get("scope") or "").strip()
        limit = str(payload.get("limit") or "20").strip()
        if not scope:
            return {"ok": False, "error": "缺少 scope"}
        today = time.strftime("%Y-%m-%d")
        rows = []
        for row in _read(os.path.join(HUMANLIKE_DIR, "proactive.txt"), 8192).splitlines():
            parts = row.split("\t")
            if parts and parts[0].strip() == scope:
                rows.append(f"{scope}\t{parts[1] if len(parts) > 1 else today}\t{limit}\t{int(time.time())}")
            else:
                rows.append(row)
        if not any(r.startswith(scope + "\t") for r in rows):
            rows.append(f"{scope}\t{today}\t{limit}\t{int(time.time())}")
        _write(os.path.join(HUMANLIKE_DIR, "proactive.txt"), "\n".join(rows) + "\n")
        return {"ok": True, "result": humanlike_state()}
    if name == "send_message":
        chat_id = str(payload.get("chat_id") or "").strip()
        text = str(payload.get("text") or "").strip()
        if not chat_id or not text:
            return {"ok": False, "error": "缺少 chat_id 或 text"}
        return {"ok": True, "result": send_message(chat_id, text)}
    return {"ok": False, "error": "未知动作"}



# ══════════════════════════════════════════════════════════════════════
# v3 扩展（2026-11-15）：配置 / 记忆 / 模型 / 群能力 / 运维监控
#                       / 导出 / 备份 / 日志流 / 自检 / 会话与 Token
#
# 约定：
#   * 所有写操作先备份、再原子写、再回读校验，失败抛 ApiError（带 HTTP 状态码）；
#   * 所有返回都是可 JSON 序列化的 dict，交给 app.py 统一包 {"ok":true,"data":...}；
#   * 只读数据库（/runtime/cosmobot.sqlite3 以 mode=ro 打开），绝不改 bot 自己的表结构。
# ══════════════════════════════════════════════════════════════════════

CONFIG_TOML_PATH = os.path.join(RUNTIME, "config.toml")
MODEL_SELECTION_PATH = os.path.join(RUNTIME, "chat-model-selection")
MEMORY_ROOT = os.path.join(RUNTIME, "memory")
BACKUP_DIR = os.path.join(OPS_BASE, "backups")
CONFIG_MAX_BYTES = 512 * 1024
MEMORY_MAX_BYTES = 256 * 1024
CHAT_EXPORT_MAX_ROWS = 200000
LOG_TAIL_MAX = 2000


# ── A. 配置编辑：GET/POST /api/v2/config/toml ───────────────────────────
def _read_bytes(path: str) -> bytes:
    with open(path, "rb") as handle:
        return handle.read()


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _stamp() -> str:
    return time.strftime("%Y%m%d-%H%M%S")


def _list_runtime_backups(prefix: str, limit: int = 10) -> list[dict]:
    """列出 /runtime 下某个前缀的备份文件（新→旧）。"""
    directory = os.path.dirname(prefix)
    base = os.path.basename(prefix)
    try:
        names = os.listdir(directory)
    except OSError:
        return []
    items = []
    for name in names:
        if not name.startswith(base):
            continue
        path = os.path.join(directory, name)
        try:
            stat = os.stat(path)
        except OSError:
            continue
        items.append({"file": name, "path": path, "size": stat.st_size,
                      "mtime": int(stat.st_mtime),
                      "mtime_text": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(stat.st_mtime))})
    items.sort(key=lambda item: item["mtime"], reverse=True)
    return items[:max(1, limit)]


def _flatten_toml(value: object, prefix: str = "") -> dict[str, object]:
    out: dict[str, object] = {}
    if isinstance(value, dict):
        for key, item in value.items():
            key_text = str(key)
            out.update(_flatten_toml(item, prefix + "." + key_text if prefix else key_text))
    else:
        out[prefix] = value
    return out


_SECRET_KEY_HINTS = ("api_key", "apikey", "token", "secret", "password", "passwd", "authorization")


def _mask_secret_text(text: object) -> object:
    value = str(text)
    if len(value) >= 12:
        return value[:4] + "…" + value[-4:]
    return "***" if value else ""


def _mask_flat_value(key: str, value: object) -> object:
    lowered = key.lower()
    if any(hint in lowered for hint in _SECRET_KEY_HINTS) and value not in ("", None, "<missing>"):
        return _mask_secret_text(value)
    return value


def _config_diff(before: dict[str, object], after: dict[str, object], limit: int = 80) -> dict:
    keys = sorted(set(before) | set(after))
    changes = []
    for key in keys:
        old = before.get(key, "<missing>")
        new = after.get(key, "<missing>")
        if old == new:
            continue
        changes.append({"key": key, "before": _mask_flat_value(key, old), "after": _mask_flat_value(key, new)})
    sections = sorted({item["key"].split(".", 1)[0] for item in changes})
    return {"count": len(changes), "sections": sections, "changes": changes[:max(1, limit)],
            "truncated": len(changes) > limit}


def _config_parsed() -> tuple[dict | None, str]:
    if tomllib is None:
        return None, "服务端缺少 tomllib（需要 Python 3.11+）"
    try:
        raw = _read_bytes(CONFIG_TOML_PATH)
    except OSError as exc:
        return None, "读取 config.toml 失败：" + str(exc)
    try:
        parsed = tomllib.loads(raw.decode("utf-8"))
    except UnicodeDecodeError as exc:
        return None, "config.toml 不是合法 UTF-8：" + str(exc)
    except tomllib.TOMLDecodeError as exc:
        return None, "config.toml 语法错误：" + str(exc)
    return (parsed if isinstance(parsed, dict) else {}), ""


def config_toml_read() -> dict:
    """GET /api/v2/config/toml：原文 + 行数 + sha256 + 备份列表。"""
    try:
        raw = _read_bytes(CONFIG_TOML_PATH)
    except OSError as exc:
        raise ApiError("读取 config.toml 失败：" + str(exc), 500)
    try:
        text = raw.decode("utf-8")
        decode_error = ""
    except UnicodeDecodeError as exc:
        text = raw.decode("utf-8", "replace")
        decode_error = str(exc)
    parsed, parse_error = _config_parsed()
    stat = os.stat(CONFIG_TOML_PATH)
    lines = text.count("\n") + (0 if text.endswith("\n") or not text else 1)
    return {
        "path": CONFIG_TOML_PATH,
        "content": text,
        "lines": lines,
        "bytes": len(raw),
        "sha256": _sha256_bytes(raw),
        "mtime": int(stat.st_mtime),
        "mtime_text": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(stat.st_mtime)),
        "mode": oct(stat.st_mode & 0o777),
        "valid": parsed is not None,
        "parse_error": decode_error or parse_error,
        "top_sections": sorted(parsed.keys()) if isinstance(parsed, dict) else [],
        "chat_providers": sorted(((parsed or {}).get("llm") or {}).get("chat_provider", {}).keys())
        if isinstance(parsed, dict) else [],
        "backups": _list_runtime_backups(CONFIG_TOML_PATH + ".bak-admin-", 10),
        "restart_required_hint": "config.toml 由 bot 启动时加载；保存后需重启 fmbot.service 才会生效（POST /api/v2/deploy/act action=restart）。",
    }


def _set_provider_effort(text: str, provider: str, effort: str) -> str:
    """在 TOML 原文里改某个 chat provider 的 reasoning_effort（保留其余格式/注释）。"""
    try:
        section = re.compile(r"^\s*\[\s*llm\.chat_provider\." + re.escape(provider) + r"\s*\]\s*$")
    except re.error:
        return text
    key_re = re.compile(r"^(\s*reasoning_effort\s*=\s*)(.+?)(\s*)$")
    lines = text.splitlines(keepends=True)
    in_section = False
    header_index = -1
    for index, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            in_section = bool(section.match(line))
            if in_section:
                header_index = index
            continue
        if in_section:
            match = key_re.match(line)
            if match:
                ending = "\n" if line.endswith("\n") else ""
                lines[index] = match.group(1) + '"' + effort + '"' + ending
                return "".join(lines)
    if header_index >= 0:
        insert_at = header_index + 1
        indent = "  "
        lines.insert(insert_at, indent + 'reasoning_effort = "' + effort + '"\n')
        return "".join(lines)
    return text


def config_toml_write(content: object, actor: str = "admin") -> dict:
    """POST /api/v2/config/toml：备份 → tomllib 校验 → 原子写 → sha256 回读校验。"""
    if tomllib is None:
        raise ApiError("服务端缺少 tomllib（需要 Python 3.11+），无法校验 TOML", 500)
    if not isinstance(content, str) or not content.strip():
        raise ApiError("content 不能为空（完整 TOML 文本）")
    try:
        raw = content.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ApiError("content 含有非法字符：" + str(exc))
    if len(raw) > CONFIG_MAX_BYTES:
        raise ApiError("配置过大：%d 字节，上限 %d 字节" % (len(raw), CONFIG_MAX_BYTES), 413)
    try:
        new_parsed = tomllib.loads(content)
    except tomllib.TOMLDecodeError as exc:
        raise ApiError("TOML 语法错误：%s" % exc)
    if not isinstance(new_parsed, dict):
        raise ApiError("TOML 顶层必须是表（table）")
    required_any = {"llm", "handler", "driver", "storage", "rpc", "memory", "tool", "log"}
    if not required_any.intersection(new_parsed.keys()):
        raise ApiError("配置缺少必要顶层段（llm/handler/driver/storage/rpc 至少一个，当前只有 %s）"
                       % (", ".join(sorted(new_parsed.keys())) or "空"))
    try:
        old_raw = _read_bytes(CONFIG_TOML_PATH)
    except OSError:
        old_raw = b""
    before_flat: dict[str, object] = {}
    if old_raw:
        try:
            before_flat = _flatten_toml(tomllib.loads(old_raw.decode("utf-8", "replace")))
        except (tomllib.TOMLDecodeError, UnicodeDecodeError):
            before_flat = {}
    new_flat = _flatten_toml(new_parsed)
    # 同一秒内多次保存时用随机后缀避免备份互相覆盖
    backup_path = CONFIG_TOML_PATH + ".bak-admin-" + _stamp() + "-" + secrets.token_hex(2)
    try:
        os.makedirs(os.path.dirname(CONFIG_TOML_PATH), exist_ok=True)
        if old_raw:
            temporary_backup = backup_path + ".tmp"
            with open(temporary_backup, "wb") as handle:
                handle.write(old_raw)
            os.chmod(temporary_backup, 0o600)
            os.replace(temporary_backup, backup_path)
    except OSError as exc:
        raise ApiError("写配置备份失败：" + str(exc), 500)
    temporary = CONFIG_TOML_PATH + ".tmp-admin-" + secrets.token_hex(4)
    try:
        with open(temporary, "w", encoding="utf-8", newline="") as handle:
            handle.write(content)
        os.chmod(temporary, 0o600)
        os.replace(temporary, CONFIG_TOML_PATH)
    except OSError as exc:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise ApiError("写 config.toml 失败：" + str(exc) + ("（已备份：" + backup_path + "）" if old_raw else ""), 500)
    try:
        readback = _read_bytes(CONFIG_TOML_PATH)
        readback_text = readback.decode("utf-8")
        tomllib.loads(readback_text)
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ApiError("写入后回读/校验失败：%s（已保留备份：%s）" % (exc, backup_path), 500)
    sha_ok = _sha256_bytes(readback) == _sha256_bytes(raw) and readback == raw
    if not sha_ok:
        raise ApiError("写入后 sha256 校验不一致（已保留备份：%s）" % backup_path, 500)
    return {
        "path": CONFIG_TOML_PATH,
        "backup": backup_path if old_raw else "",
        "bytes": len(readback),
        "lines": readback_text.count("\n") + (0 if readback_text.endswith("\n") or not readback_text else 1),
        "sha256": _sha256_bytes(readback),
        "verified": True,
        "changed": readback != old_raw,
        "diff": _config_diff(before_flat, new_flat),
        "mode": oct(os.stat(CONFIG_TOML_PATH).st_mode & 0o777),
        "restart_required": True,
        "applied": False,
        "note": "已备份并校验；config.toml 在 bot 启动时加载，需要重启 fmbot.service 生效（POST /api/v2/deploy/act {\"action\":\"restart\"}）。",
    }


# ── B. 记忆 / 人设文件：/runtime/memory/** ─────────────────────────────
def _memory_clean_rel(rel_path: object) -> str:
    raw = str(rel_path or "").strip().replace("\\", "/").lstrip("/")
    parts = [part for part in raw.split("/") if part not in ("", ".")]
    if any(part == ".." for part in parts):
        raise ApiError("非法路径：不允许出现 ..")
    if any(part.lower() in (".git", "__pycache__") for part in parts):
        raise ApiError("不允许访问 .git / __pycache__")
    return "/".join(parts)


def _memory_resolve(rel_path: object, allow_empty: bool = False) -> tuple[str, str]:
    rel = _memory_clean_rel(rel_path)
    if not rel and not allow_empty:
        raise ApiError("缺少 path（相对于 /runtime/memory 的路径）")
    root_real = os.path.realpath(MEMORY_ROOT)
    target_real = os.path.realpath(os.path.join(MEMORY_ROOT, rel))
    if target_real == root_real and rel:
        raise ApiError("非法路径")
    if not (target_real == root_real or target_real.startswith(root_real + os.sep)):
        raise ApiError("路径越界：只允许 /runtime/memory/**", 403)
    if "/.git/" in target_real + os.sep or target_real.endswith(os.sep + ".git"):
        raise ApiError("不允许访问 .git", 403)
    return rel, target_real


def memory_tree(rel_path: object = "", max_entries: int = 2000, max_depth: int = 6) -> dict:
    """GET /api/v2/memory/tree：/runtime/memory 目录树（文件+大小+修改时间）。"""
    rel = _memory_clean_rel(rel_path)
    root_real = os.path.realpath(MEMORY_ROOT)
    base_real = os.path.realpath(os.path.join(MEMORY_ROOT, rel)) if rel else root_real
    if not (base_real == root_real or base_real.startswith(root_real + os.sep)):
        raise ApiError("路径越界：只允许 /runtime/memory/**", 403)
    if not os.path.isdir(base_real):
        raise ApiError("目录不存在：/runtime/memory/" + rel, 404)
    entries: list[dict] = []
    truncated = False
    queue: list[tuple[str, str, int]] = [(base_real, rel, 0)]
    while queue:
        current, current_rel, depth = queue.pop(0)
        try:
            names = os.listdir(current)
        except OSError:
            continue
        names.sort(key=lambda name: (not os.path.isdir(os.path.join(current, name)), name.lower()))
        for name in names:
            if name.lower() in (".git", "__pycache__"):
                continue
            full = os.path.join(current, name)
            child_rel = (current_rel + "/" + name) if current_rel else name
            try:
                stat = os.stat(full)
            except OSError:
                continue
            is_dir = os.path.isdir(full)
            entries.append({
                "path": child_rel,
                "name": name,
                "type": "dir" if is_dir else "file",
                "depth": depth + 1,
                "size": 0 if is_dir else stat.st_size,
                "mtime": int(stat.st_mtime),
                "mtime_text": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(stat.st_mtime)),
            })
            if len(entries) >= max_entries:
                truncated = True
                break
            if is_dir and depth + 1 < max_depth:
                queue.append((full, child_rel, depth + 1))
        if truncated:
            break
    dirs = sum(1 for item in entries if item["type"] == "dir")
    return {
        "root": MEMORY_ROOT,
        "path": rel,
        "entries": entries,
        "count": len(entries),
        "dirs": dirs,
        "files": len(entries) - dirs,
        "truncated": truncated,
        "max_entries": max_entries,
        "max_depth": max_depth,
        "backup_suffix": "*.bak-admin-<时间>",
        "note": "只允许 /runtime/memory/**；.git / __pycache__ 已隐藏。",
    }


def memory_file_read(rel_path: object) -> dict:
    """GET /api/v2/memory/file?path=：读 UTF-8 文本（上限 256KB）。"""
    rel, target = _memory_resolve(rel_path)
    if os.path.isdir(target):
        raise ApiError("这是一个目录，不是文件：" + rel)
    if not os.path.isfile(target):
        raise ApiError("文件不存在：" + rel, 404)
    try:
        stat = os.stat(target)
        raw = _read_bytes(target)
    except OSError as exc:
        raise ApiError("读取文件失败：" + str(exc), 500)
    if len(raw) > MEMORY_MAX_BYTES:
        raise ApiError("文件过大：%d 字节，读写上限 %d 字节（可用数据浏览器/文件系统查看）"
                       % (len(raw), MEMORY_MAX_BYTES), 413)
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ApiError("不是 UTF-8 文本文件：" + str(exc), 415)
    return {
        "path": rel,
        "absolute": target,
        "content": text,
        "bytes": len(raw),
        "lines": text.count("\n") + (0 if text.endswith("\n") or not text else 1),
        "sha256": _sha256_bytes(raw),
        "mtime": int(stat.st_mtime),
        "mtime_text": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(stat.st_mtime)),
        "limit_bytes": MEMORY_MAX_BYTES,
    }


def memory_file_write(rel_path: object, content: object, actor: str = "admin") -> dict:
    """POST /api/v2/memory/file：白名单路径 + 备份 + 原子写 + sha256 回读校验。"""
    rel, target = _memory_resolve(rel_path)
    if os.path.isdir(target):
        raise ApiError("目标是一个目录，不能写入：" + rel)
    if not isinstance(content, str):
        raise ApiError("content 必须是字符串")
    try:
        raw = content.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ApiError("content 含有非法字符：" + str(exc))
    if len(raw) > MEMORY_MAX_BYTES:
        raise ApiError("内容过大：%d 字节，上限 %d 字节" % (len(raw), MEMORY_MAX_BYTES), 413)
    backup_path = ""
    try:
        if os.path.isfile(target):
            # 同一秒内多次保存时用随机后缀避免备份互相覆盖
            backup_path = target + ".bak-admin-" + _stamp() + "-" + secrets.token_hex(2)
            with open(backup_path, "wb") as handle:
                handle.write(_read_bytes(target))
    except OSError as exc:
        raise ApiError("写备份失败：" + str(exc), 500)
    temporary = target + ".tmp-admin-" + secrets.token_hex(4)
    try:
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(temporary, "w", encoding="utf-8", newline="") as handle:
            handle.write(content)
        os.replace(temporary, target)
    except OSError as exc:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise ApiError("写文件失败：" + str(exc), 500)
    try:
        readback = _read_bytes(target)
    except OSError as exc:
        raise ApiError("写入后回读失败：" + str(exc) + "（备份：" + (backup_path or "无") + "）", 500)
    verified = readback == raw
    if not verified:
        raise ApiError("写入后 sha256 校验不一致（备份：%s）" % (backup_path or "无"), 500)
    return {
        "path": rel,
        "absolute": target,
        "backup": backup_path,
        "bytes": len(readback),
        "sha256": _sha256_bytes(readback),
        "verified": True,
        "created": not bool(backup_path),
        "applied": True,
        "note": "记忆文件由 bot 运行时直接读取，保存即生效；已保留 .bak-admin-<时间> 备份。",
    }


def memory_file_delete(rel_path: object, actor: str = "admin") -> dict:
    """DELETE /api/v2/memory/file 或 POST /api/v2/memory/delete：备份后删除。"""
    rel, target = _memory_resolve(rel_path)
    if os.path.isdir(target):
        raise ApiError("目标是一个目录，不支持删除：" + rel)
    if not os.path.isfile(target):
        raise ApiError("文件不存在：" + rel, 404)
    backup_path = target + ".bak-admin-del-" + _stamp() + "-" + secrets.token_hex(2)
    try:
        with open(backup_path, "wb") as handle:
            handle.write(_read_bytes(target))
        os.unlink(target)
    except OSError as exc:
        raise ApiError("删除文件失败：" + str(exc), 500)
    return {
        "path": rel,
        "absolute": target,
        "backup": backup_path,
        "deleted": True,
        "note": "文件已备份后删除，如需恢复可从同目录 .bak-admin-del-* 还原。",
    }


def memory_health() -> dict:
    """GET /api/v2/memory/health：扫描 /runtime/memory 统计分布、空文件、超大文件与冗余备份。"""
    root_real = os.path.realpath(MEMORY_ROOT)
    categories: dict[str, dict[str, int]] = {}
    empty_files: list[dict] = []
    large_files: list[dict] = []
    backup_files: list[dict] = []
    total_files = 0
    total_bytes = 0
    for dirpath, dirnames, filenames in os.walk(root_real):
        dirnames[:] = [d for d in dirnames if d not in (".git", "__pycache__")]
        for fn in filenames:
            full = os.path.join(dirpath, fn)
            rel = os.path.relpath(full, root_real).replace("\\", "/")
            try:
                sz = os.path.getsize(full)
            except OSError:
                sz = 0
            if ".bak-admin" in fn:
                backup_files.append({"path": rel, "bytes": sz})
                continue
            total_files += 1
            total_bytes += sz
            parts = rel.split("/")
            cat = "/".join(parts[:2]) if len(parts) >= 2 else (parts[0] if parts else "root")
            entry = categories.setdefault(cat, {"count": 0, "bytes": 0})
            entry["count"] += 1
            entry["bytes"] += sz
            if sz == 0:
                empty_files.append({"path": rel, "bytes": sz})
            elif sz > 65536:
                large_files.append({"path": rel, "bytes": sz})
    cat_list = sorted(
        [{"category": k, "count": v["count"], "bytes": v["bytes"]} for k, v in categories.items()],
        key=lambda x: -x["count"],
    )
    return {
        "total_files": total_files,
        "total_bytes": total_bytes,
        "categories": cat_list,
        "empty_files": empty_files[:50],
        "large_files": large_files[:50],
        "backup_count": len(backup_files),
        "backup_bytes": sum(b["bytes"] for b in backup_files),
        "backup_files": backup_files[:50],
    }


def memory_cleanup(actor: str = "admin") -> dict:
    """POST /api/v2/memory/cleanup：清理 /runtime/memory 下的 *.bak-admin* 冗余备份文件。"""
    root_real = os.path.realpath(MEMORY_ROOT)
    removed = 0
    freed = 0
    for dirpath, dirnames, filenames in os.walk(root_real):
        dirnames[:] = [d for d in dirnames if d not in (".git", "__pycache__")]
        for fn in filenames:
            if ".bak-admin" not in fn:
                continue
            full = os.path.join(dirpath, fn)
            try:
                sz = os.path.getsize(full)
                os.unlink(full)
                removed += 1
                freed += sz
            except OSError:
                pass
    return {"removed": removed, "freed_bytes": freed, "actor": actor}


def doctor_check(domain: Callable[..., Any], rpc: Callable[..., Any]) -> dict:
    """GET /api/v2/doctor：7 项核心全链路快速体检。"""
    checks: list[dict] = []

    # 1. FM Bot Core (18800)
    try:
        t0 = time.monotonic()
        fh = _fmbot_req("GET", "/health", timeout=3.0)
        ms = round((time.monotonic() - t0) * 1000, 1)
        ok = bool(fh.get("ok"))
        checks.append({
            "id": "fmbot_core",
            "name": "FM Bot 核心服务 (18800)",
            "ok": ok,
            "level": "ok" if ok else "bad",
            "detail": (
                f"在线 ({ms} ms · 模型 {fh.get('primary_provider')} · 技能 {fh.get('custom_skills', 0)} · "
                f"QQ {'ON' if fh.get('onebot_enabled') else 'OFF'} / MX {'ON' if fh.get('matrix_enabled') else 'OFF'})"
                if ok else str(fh.get("error") or "无响应")[:120]
            ),
        })
    except Exception as exc:
        checks.append({"id": "fmbot_core", "name": "FM Bot 核心服务 (18800)", "ok": False, "level": "bad", "detail": str(exc)[:120]})

    # 2. fm-domain & /humanlike
    try:
        from urllib.request import urlopen
        t1 = time.monotonic()
        with urlopen("http://fm-domain:8077/humanlike", timeout=2.5) as resp:
            hl = json.loads(resp.read().decode("utf-8"))
        ms1 = round((time.monotonic() - t1) * 1000, 1)
        sc_cnt = len(hl.get("scopes") or []) if isinstance(hl, dict) else 0
        checks.append({"id": "fm_domain", "name": "FM-Domain 与拟人接口", "ok": True, "level": "ok",
                       "detail": f"正常 ({ms1} ms · 已开启拟人 {sc_cnt} 会话)"})
    except Exception as exc:
        checks.append({"id": "fm_domain", "name": "FM-Domain 与拟人接口", "ok": False, "level": "bad", "detail": str(exc)[:120]})

    # 3. SQLite 全量聊天记录库
    try:
        ov = _fmbot_req("GET", "/v1/admin/overview", timeout=3.0)
        if "messages" in ov:
            cnt = int(ov["messages"])
            checks.append({"id": "chat_db", "name": "全量聊天记录库 (fmbot.db)", "ok": True, "level": "ok",
                           "detail": f"可读 · 共 {cnt:,} 条全量消息"})
        else:
            cnt = _query("SELECT COUNT(*) n FROM chat_log")[0]["n"]
            checks.append({"id": "chat_db", "name": "聊天记录库 (cosmobot.sqlite3)", "ok": True, "level": "ok",
                           "detail": f"可读 · 共 {cnt:,} 条历史消息"})
    except Exception as exc:
        checks.append({"id": "chat_db", "name": "全量聊天记录库 (fmbot.db)", "ok": False, "level": "bad", "detail": str(exc)[:120]})

    # 4. 媒体图片缓存
    media_dir = os.path.join(RUNTIME, "media-cache")
    try:
        mc = _query("SELECT COUNT(*) n FROM media_files")[0]["n"]
        dir_ok = os.path.isdir(media_dir)
        checks.append({"id": "media_cache", "name": "历史图片媒体库", "ok": dir_ok, "level": "ok" if dir_ok else "warn",
                       "detail": f"索引 {mc:,} 条 · media-cache {'就绪' if dir_ok else '目录缺失'}"})
    except Exception as exc:
        checks.append({"id": "media_cache", "name": "历史图片媒体库", "ok": False, "level": "warn", "detail": str(exc)[:120]})

    # 5. 记忆目录
    try:
        mh = memory_health()
        checks.append({"id": "memory_dir", "name": "记忆与人设目录 (/runtime/memory)", "ok": True, "level": "ok",
                       "detail": f"{mh['total_files']} 个文件 · 冗余备份 {mh['backup_count']} 个"})
    except Exception as exc:
        checks.append({"id": "memory_dir", "name": "记忆与人设目录 (/runtime/memory)", "ok": False, "level": "warn", "detail": str(exc)[:120]})

    # 6. config.toml
    parsed, err = _config_parsed()
    checks.append({"id": "config_toml", "name": "核心配置 (config.toml)", "ok": parsed is not None, "level": "ok" if parsed is not None else "bad",
                   "detail": "TOML 解析通过" if parsed is not None else (err or "解析失败")})

    # 7. 群备注别名文件
    aliases = _load_group_aliases()
    checks.append({"id": "group_aliases", "name": "群备注名与持久化数据 (/data)", "ok": os.path.isdir("/data"), "level": "ok",
                   "detail": f"已配置 {len(aliases)} 个自定义群名"})

    passed = sum(1 for c in checks if c["ok"])
    return {"passed": passed, "total": len(checks), "all_ok": passed == len(checks), "checks": checks}


def fm_plugins_state() -> dict:
    """10 个 FM 插件真启用状态，与能力卡同源：
    plugins/*/plugin.yaml 的 enabled（未写默认开）+ fmbot.db kv_state.tool_disabled。
    任一源读不到就明说，不拿默认全开冒充。"""
    plugins_dir = os.environ.get("FM_PLUGINS_DIR", "/fmbot-plugins")
    disabled: set = set()
    db_ok = True
    db_err = ""
    try:
        conn = sqlite3.connect("file:/fmbot-data/fmbot.db?mode=ro&immutable=1", uri=True, timeout=3)
        try:
            row = conn.execute("SELECT value FROM kv_state WHERE key='tool_disabled'").fetchone()
        finally:
            conn.close()
        if row:
            parsed = json.loads(row[0] or "{}")
            if isinstance(parsed, dict):
                disabled = {str(k) for k, v in parsed.items() if v}
    except Exception as exc:
        db_ok = False
        db_err = str(exc)[:160]
    items: list = []
    dir_ok = os.path.isdir(plugins_dir)
    if dir_ok:
        for name in sorted(os.listdir(plugins_dir)):
            mf = os.path.join(plugins_dir, name, "plugin.yaml")
            if not os.path.isfile(mf):
                continue
            pid = name
            pname = name
            version = ""
            desc = ""
            yaml_enabled = True
            yaml_explicit = False
            try:
                with open(mf, encoding="utf-8", errors="ignore") as fh:
                    for raw in fh:
                        if not raw.strip() or raw[:1] in (" ", "\t", "#"):
                            continue
                        ln = raw.strip()
                        if ln.startswith("config:"):
                            break
                        for key in ("id", "name", "version", "description"):
                            if ln.startswith(key + ":"):
                                val = ln.split(":", 1)[1].strip().strip("'\"")
                                if key == "id" and val:
                                    pid = val
                                elif key == "name" and val:
                                    pname = val
                                elif key == "version":
                                    version = val
                                elif key == "description":
                                    desc = val
                        if ln.startswith("enabled:"):
                            yaml_explicit = True
                            yaml_enabled = ln.split(":", 1)[1].strip().lower() not in ("false", "no", "0", "off")
            except Exception as exc:
                items.append({"id": pid, "name": pname, "version": version, "description": desc,
                              "yaml_enabled": None, "yaml_explicit": False, "db_disabled": None,
                              "enabled": None, "error": str(exc)[:160]})
                continue
            db_disabled = pid in disabled or pname in disabled
            items.append({
                "id": pid, "name": pname, "version": version, "description": desc,
                "yaml_enabled": yaml_enabled, "yaml_explicit": yaml_explicit,
                "db_disabled": db_disabled if db_ok else None,
                "enabled": bool(yaml_enabled and not db_disabled) if db_ok else None,
            })
    return {
        "ok": bool(dir_ok and items),
        "dir_ok": dir_ok,
        "db_ok": db_ok,
        "error": "" if dir_ok else f"插件目录未挂载或不存在（{plugins_dir}），读不到 plugin.yaml",
        "db_error": db_err,
        "source": "plugin.yaml enabled + fmbot.db tool_disabled（与 FM 能力卡同源）",
        "items": items,
        "total": len(items),
        "enabled_count": sum(1 for it in items if it.get("enabled")),
    }


def plugins_get() -> dict:
    # 桥策略开关：桥不可达时 plugins/stats 一律空、ok=False 明说离线，
    # 不再用写死默认值装全开；触发计数是桥进程内存计数，重启清零。
    plugins_data: dict = {}
    stats_data: dict = {}
    active_model = ""
    traces: list = []
    ok = False
    err = ""
    try:
        from urllib.request import urlopen
        with urlopen("http://172.20.0.1:18788/health", timeout=2.5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        if isinstance(data, dict) and isinstance(data.get("plugins"), dict):
            plugins_data = dict(data["plugins"])
            stats_data = data.get("plugin_stats") or {}
            active_model = str(data.get("active_model") or "")
            ok = True
        else:
            err = "桥 health 返回里没有 plugins 字段"
        if ok:
            try:
                with urlopen("http://172.20.0.1:18788/traces?limit=15", timeout=2.0) as tresp:
                    tdata = json.loads(tresp.read().decode("utf-8"))
                if isinstance(tdata, dict) and isinstance(tdata.get("traces"), list):
                    traces = tdata["traces"]
            except Exception:
                pass
    except Exception as exc:
        err = str(exc)
    out = {"ok": ok, "bridge_online": ok, "source": "fm-agy-bridge",
           "plugins": plugins_data, "stats": stats_data,
           "stats_note": "触发计数为桥进程内存计数，桥重启后清零",
           "active_model": active_model, "traces": traces,
           "fm_plugins": fm_plugins_state()}
    if err:
        out["error"] = err
    return out


def plugins_set(payload: dict) -> dict:
    from urllib.request import Request, urlopen
    req = Request(
        "http://172.20.0.1:18788/plugins",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urlopen(req, timeout=2.5) as resp:
        return json.loads(resp.read().decode("utf-8"))


def memory_sleep(actor: str = "admin") -> dict:
    """整理长期记忆文件：去重连续重复行、压缩多余空行、清理 7 天前冗余备份并写 sleep-log.md。"""
    root_real = os.path.realpath(MEMORY_ROOT)
    cleaned_files = 0
    lines_saved = 0
    removed_baks = 0
    cutoff = time.time() - 7 * 86400

    for sub in ("qq/sender", "qq/chat", "qq/humanlike"):
        sub_dir = os.path.join(root_real, sub)
        if not os.path.isdir(sub_dir):
            continue
        for dirpath, _, filenames in os.walk(sub_dir):
            for fn in filenames:
                full = os.path.join(dirpath, fn)
                if ".bak-admin" in fn:
                    try:
                        if os.path.getmtime(full) < cutoff:
                            os.unlink(full)
                            removed_baks += 1
                    except OSError:
                        pass
                    continue
                if not fn.endswith(".md"):
                    continue
                try:
                    with open(full, "r", encoding="utf-8") as h:
                        orig = h.read()
                except Exception:
                    continue
                out_lines: list[str] = []
                prev_nonempty = None
                blank_run = 0
                for raw in orig.splitlines():
                    line = raw.rstrip()
                    if not line:
                        blank_run += 1
                        if blank_run <= 1:
                            out_lines.append("")
                        continue
                    blank_run = 0
                    if line == prev_nonempty:
                        continue
                    prev_nonempty = line
                    out_lines.append(line)
                new_text = "\n".join(out_lines).strip() + ("\n" if out_lines else "")
                if new_text != orig:
                    diff = max(0, len(orig.splitlines()) - len(new_text.splitlines()))
                    lines_saved += diff
                    cleaned_files += 1
                    tmp = full + ".tmp-sleep-" + secrets.token_hex(3)
                    with open(tmp, "w", encoding="utf-8", newline="") as h:
                        h.write(new_text)
                    os.replace(tmp, full)

    log_path = os.path.join(root_real, "self", "sleep-log.md")
    os.makedirs(os.path.dirname(log_path), exist_ok=True)
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    entry = f"- `{stamp}` ({actor})：整理 {cleaned_files} 个记忆文件，精简 {lines_saved} 行重复/空行，清理旧备份 {removed_baks} 个\n"
    try:
        with open(log_path, "a", encoding="utf-8") as h:
            h.write(entry)
    except OSError:
        pass
    return {"cleaned_files": cleaned_files, "lines_saved": lines_saved, "removed_baks": removed_baks, "at": stamp}


# ── C. 模型：GET /api/v2/models · POST /api/v2/models/switch ───────────
def _mask_api_key(value: object) -> str:
    text = str(value or "")
    if not text:
        return ""
    if len(text) >= 12:
        return text[:4] + "…" + text[-4:]
    return "***"


def _llm_sections() -> tuple[dict, dict, dict, str]:
    parsed, error = _config_parsed()
    if parsed is None:
        raise ApiError(error or "解析 config.toml 失败", 500)
    llm = parsed.get("llm") if isinstance(parsed.get("llm"), dict) else {}
    chat = llm.get("chat_provider") if isinstance(llm.get("chat_provider"), dict) else {}
    image = llm.get("image_provider") if isinstance(llm.get("image_provider"), dict) else {}
    audio = llm.get("audio_provider") if isinstance(llm.get("audio_provider"), dict) else {}
    return chat, image, audio, error


def models_overview(rpc: Callable[..., Any] | None = None) -> dict:
    """GET /api/v2/models：实时从 FMBot (/v1/config) 读取当前主模型家族与配置列表。"""
    chat, image, audio, _error = _llm_sections()
    fb_cfg = _fmbot_req("GET", "/v1/config", timeout=4.0)
    fb_p = str(fb_cfg.get("primary_provider") or "").strip().lower()
    agy_m = str(fb_cfg.get("agy_model") or "").strip()
    codex_m = str(fb_cfg.get("codex_model") or "").strip() or "gpt-6.2-sol"
    ds_m = str(fb_cfg.get("deepseek_model") or "").strip() or "deepseek-chat"
    cur_effort = str(fb_cfg.get("reasoning_effort") or "").strip().lower() or "low"
    _bridge = _codex_bridge_cfg()
    if _bridge.get("model"):
        codex_m = str(_bridge["model"]).strip()
    if fb_p == "codex" and _bridge.get("effort"):
        cur_effort = str(_bridge["effort"]).strip().lower()
    _sel = _selected_profile()
    if _sel.get("provider"):
        fb_p = str(_sel["provider"]).strip().lower()
        if _sel.get("effort"):
            cur_effort = str(_sel["effort"]).strip().lower()
        if fb_p == "agy" and _sel.get("model"):
            agy_m = str(_sel["model"]).strip()
        elif fb_p == "deepseek" and _sel.get("model"):
            ds_m = str(_sel["model"]).strip()
    if not (fb_p == "agy" and _sel.get("model")):
        # 选中档案不是 agy 时，Gemini 卡仍以 agy 桥 active_model 为准展示
        _bridge_m = _agy_bridge_active_model()
        if _bridge_m:
            agy_m = _bridge_m
    if not agy_m:
        agy_m = "gemini-4-neon-medium"
    if fb_p == "agy":
        cur_effort = (str(_sel.get("effort") or "").strip().lower()
                      or _model_effort_suffix(agy_m) or cur_effort or "medium")
    apifuli_m = str(_apifuli_cfg().get("model") or "").strip()
    if fb_p == "apifuli" and _sel.get("model"):
        apifuli_m = str(_sel["model"]).strip()

    provider_alias = {"agy": "agy-acp", "codex": "fm-codex", "deepseek": "deepseek-flash", "apifuli": "apifuli"}
    current_provider = provider_alias.get(fb_p, "")
    if not current_provider:
        current_provider = _read(MODEL_SELECTION_PATH, 4096).strip() or "agy-acp"

    providers = []
    for name in sorted(chat.keys()):
        profile = chat.get(name) if isinstance(chat.get(name), dict) else {}
        providers.append({
            "provider": name,
            "model": str(profile.get("model") or ""),
            "base_url": str(profile.get("base_url") or ""),
            "reasoning_effort": str(profile.get("reasoning_effort") or ""),
            "timeout": profile.get("timeout"),
            "api_key_configured": bool(profile.get("api_key")),
            "api_key_masked": _mask_api_key(profile.get("api_key")),
            "current": name == current_provider,
            "source": "fmbot" if fb_p else "config.toml",
        })
    image_providers = []
    for name in sorted(image.keys()):
        profile = image.get(name) if isinstance(image.get(name), dict) else {}
        image_providers.append({
            "provider": name,
            "model": str(profile.get("model") or ""),
            "base_url": str(profile.get("base_url") or ""),
            "protocol": str(profile.get("protocol") or ""),
            "timeout": profile.get("timeout"),
            "api_key_configured": bool(profile.get("api_key")),
            "api_key_masked": _mask_api_key(profile.get("api_key")),
        })
    audio_providers = []
    for name in sorted(audio.keys()):
        profile = audio.get(name) if isinstance(audio.get(name), dict) else {}
        audio_providers.append({
            "provider": name,
            "model": str(profile.get("model") or ""),
            "base_url": str(profile.get("base_url") or ""),
            "api_key_configured": bool(profile.get("api_key")),
            "api_key_masked": _mask_api_key(profile.get("api_key")),
        })

    families = [
        {
            "id": "gemini",
            "title": "Gemini 系列（Antigravity 主通道）",
            "hot_switch": True,
            "badge": "热切换 · 多模态识图",
            "models": [
                {
                    "id": "gemini-4-neon",
                    "name": "Gemini 4 Neon",
                    "provider": "agy-acp",
                    "desc": "日常主力多模态大模型（gemini-4-neon-medium），快速响应且支持读图",
                    "active": current_provider == "agy-acp" and "neon" in agy_m,
                    "current_effort": _model_effort_suffix(agy_m) if "neon" in agy_m else "medium",
                    "efforts": ["low", "medium", "high"],
                },
                {
                    "id": "gemini-4-hydrogen",
                    "name": "Gemini 4 Hydrogen",
                    "provider": "agy-acp",
                    "desc": "上一代主力多模态大模型，快速响应且支持读图",
                    "active": current_provider == "agy-acp" and "hydrogen" in agy_m,
                    "current_effort": _model_effort_suffix(agy_m) if "hydrogen" in agy_m else "medium",
                    "efforts": ["low", "medium", "high"],
                },
                {
                    "id": "gemini-3.1-pro",
                    "name": "Gemini 3.1 Pro",
                    "provider": "agy-acp",
                    "desc": "深度推理与长文档分析模型",
                    "active": current_provider == "agy-acp" and "3.1" in agy_m,
                    "current_effort": cur_effort if current_provider == "agy-acp" else "medium",
                    "efforts": ["low", "medium", "high"],
                },
            ],
        },
        {
            "id": "codex",
            "title": "OpenAI Codex / GPT 系列",
            "hot_switch": True,
            "badge": "热切换 · 代码与画图接力",
            "models": [
                {
                    "id": "gpt-6.3-astra",
                    "name": "GPT-6.3-Astra",
                    "provider": "fm-codex",
                    "desc": "Codex 最新旗舰（额度较少）",
                    "active": current_provider == "fm-codex" and codex_m == "gpt-6.3-astra",
                    "current_effort": cur_effort if current_provider == "fm-codex" else "low",
                    "efforts": ["low", "medium", "high"],
                },
                {
                    "id": "gpt-6.2-sol",
                    "name": "GPT-6.2-Sol",
                    "provider": "fm-codex",
                    "desc": "Codex 日常主力，轻度思考，支持复杂推理与多模态识图",
                    "active": current_provider == "fm-codex" and codex_m == "gpt-6.2-sol",
                    "current_effort": cur_effort if current_provider == "fm-codex" else "low",
                    "efforts": ["low", "medium", "high"],
                },
                {
                    "id": "gpt-5.4",
                    "name": "GPT-5.4",
                    "provider": "fm-codex",
                    "desc": "稳定兼容版 GPT-5.4 通道",
                    "active": current_provider == "fm-codex" and codex_m == "gpt-5.4",
                    "current_effort": cur_effort if current_provider == "fm-codex" else "medium",
                    "efforts": ["low", "medium", "high"],
                },
            ],
        },
        {
            "id": "deepseek",
            "title": "DeepSeek 系列（保底热备）",
            "hot_switch": True,
            "badge": "热切换 · 永不宕机兜底",
            "models": [
                {
                    "id": "deepseek-chat",
                    "name": "DeepSeek-V4.1-Flash",
                    "provider": "deepseek-flash",
                    "desc": "超低延迟纯文本对话与高并发兜底通道",
                    "active": current_provider.startswith("deepseek"),
                    "current_effort": "low",
                    "efforts": ["low", "high"],
                },
            ],
        },
    ]
    active_model = agy_m if current_provider == "agy-acp" else (codex_m if current_provider == "fm-codex" else (apifuli_m if current_provider == "apifuli" else ds_m))
    active_label = f"{active_model} ({fb_p or current_provider})"
    return {
        "config_path": CONFIG_TOML_PATH,
        "selection_path": MODEL_SELECTION_PATH,
        "current_provider": current_provider,
        "current_model": active_model,
        "current_effort": cur_effort,
        "active_model_label": active_label,
        "families": families,
        "chat_providers": providers,
        "image_providers": image_providers,
        "audio_providers": audio_providers,
        "chat_provider_names": [item["provider"] for item in providers],
        "efforts": ["low", "medium", "high"],
        "rpc": {"ok": bool(fb_p), "error": str(fb_cfg.get("error") or ""), "models": [], "endpoint": "fmbot /v1/config"},
        "switch_endpoint": "POST /api/v2/models/switch {provider, model_id?, effort?}",
        "note": "所有模型与思维强度均直接热切换生效，无需重启服务。",
    }



# ── apifuli 中转站供应商 ──────────────────────────────────────────────
APIFULI_BASE = "https://apifuli.com/v1"
APIFULI_CFG = "/data/apifuli.json"
APIFULI_SPEED_HIST = "/data/apifuli-speed-history.json"
APIFULI_BAL_HIST = "/data/apifuli-balance-history.json"

def _apifuli_read_json(path, default):
    try:
        obj = json.loads(open(path, encoding="utf-8").read())
        return obj
    except Exception:
        return default

def _apifuli_write_json(path, obj):
    try:
        tmp = path + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(obj, fh, ensure_ascii=False)
        os.replace(tmp, path)
    except Exception:
        pass

def _apifuli_speed_history():
    h = _apifuli_read_json(APIFULI_SPEED_HIST, [])
    return h if isinstance(h, list) else []

def _apifuli_record_balance(balance):
    import time as _t
    now = int(_t.time())
    hist = _apifuli_read_json(APIFULI_BAL_HIST, [])
    if not isinstance(hist, list):
        hist = []
    if balance and balance.get("today_cost") is not None:
        if not hist or now - int(hist[-1].get("ts") or 0) >= 60:
            hist.append({"ts": now, "remaining": balance.get("remaining"),
                         "today_cost": balance.get("today_cost"),
                         "today_requests": balance.get("today_requests"),
                         "today_tokens": balance.get("today_tokens")})
            hist = hist[-500:]
            _apifuli_write_json(APIFULI_BAL_HIST, hist)
    day_start = now - (now + 8*3600) % 86400
    return [x for x in hist if int(x.get("ts") or 0) >= day_start][-60:]

# 2026-12-13 逐档实测供应商支持（none/minimal 对 sol/astra 被拒并给出可用列表）
APIFULI_EFFORTS = {
    "codex-auto-review": ["none", "minimal", "low", "medium", "high", "xhigh", "max"],
    "gpt-6.1-sol": ["low", "medium", "high", "xhigh", "max"],
    "gpt-6.2-sol": ["none", "minimal", "low", "medium", "high", "xhigh", "max"],
    "gpt-6.3-astra": ["low", "medium", "high", "xhigh", "max"],
}
APIFULI_DEFAULT_EFFORTS = ["low", "medium", "high", "xhigh", "max"]

def _apifuli_cfg() -> dict:
    try:
        obj = json.loads(open(APIFULI_CFG, encoding="utf-8").read())
        return obj if isinstance(obj, dict) else {}
    except Exception:
        return {}

def _apifuli_http(path: str, payload=None, timeout=20.0, stream=False):
    from urllib.request import Request, urlopen
    key = str(_apifuli_cfg().get("api_key") or "").strip()
    if not key:
        raise ApiError("请先填写 apifuli API key", 400)
    data = json.dumps(payload).encode() if payload is not None else None
    req = Request(APIFULI_BASE + path, data=data, method="POST" if payload is not None else "GET",
                  headers={"Authorization": "Bearer " + key, "Content-Type": "application/json", "Accept": "application/json", "User-Agent": "OpenAI/Python 1.58.1"})  # Cloudflare 拦 urllib UA
    return urlopen(req, timeout=timeout)

def apifuli_status(fetch_models=False) -> dict:
    cfg = _apifuli_cfg()
    out = {"ok": True, "provider": "apifuli", "base_url": APIFULI_BASE,
           "configured": bool(str(cfg.get("api_key") or "").strip()),
           "api_key_masked": _mask_api_key(cfg.get("api_key")),
           "model": str(cfg.get("model") or ""), "models": [],
           "model_efforts": APIFULI_EFFORTS, "default_efforts": APIFULI_DEFAULT_EFFORTS,
           "balance": None, "speed_history": _apifuli_speed_history()[-30:], "balance_trend": []}
    if out["configured"]:
        try:
            with _apifuli_http("/usage", timeout=15.0) as resp:
                u = json.loads(resp.read().decode("utf-8", "replace"))
            usage = u.get("usage") if isinstance(u, dict) else {}
            today = (usage or {}).get("today") or {}
            total = (usage or {}).get("total") or {}
            out["balance"] = {
                "remaining": u.get("remaining", u.get("balance")),
                "unit": u.get("unit") or "USD",
                "plan": u.get("planName") or "",
                "valid": bool(u.get("isValid", True)),
                "today_cost": today.get("actual_cost", today.get("cost")),
                "total_cost": total.get("actual_cost", total.get("cost")),
                "today_requests": today.get("requests"),
                "total_requests": total.get("requests"),
                "today_tokens": today.get("total_tokens"),
            }
        except Exception as exc:
            out["balance_error"] = f"余额接口读取失败：{type(exc).__name__}: {str(exc)[:120]}"
        out["balance_trend"] = _apifuli_record_balance(out.get("balance"))
    if fetch_models:
        if not out["configured"]:
            out["error"] = "请先填写 apifuli API key"
            return out
        try:
            with _apifuli_http("/models", timeout=20.0) as resp:
                data = json.loads(resp.read().decode("utf-8", "replace"))
            items = data.get("data") if isinstance(data, dict) else data
            out["models"] = sorted({str(x.get("id")) for x in (items or []) if isinstance(x, dict) and x.get("id")})
        except ApiError:
            raise
        except Exception as exc:
            # 上游 403 等故障时降级为已知模型列表，页面照常可用
            out["models"] = sorted(set(APIFULI_EFFORTS) | {"codex-auto-review"})
            out["models_fallback"] = True
            out["error"] = f"拉取模型失败：{type(exc).__name__}: {str(exc)[:160]}"
    return out

def apifuli_save(api_key, model) -> dict:
    cfg = _apifuli_cfg()
    key = str(api_key or "").strip()
    if key:
        if len(key) < 8 or len(key) > 512 or not key.isprintable() or " " in key:
            raise ApiError("API key 格式无效")
        cfg["api_key"] = key
    m = str(model or "").strip()
    if m:
        if len(m) > 128 or not m.isprintable():
            raise ApiError("模型名无效")
        cfg["model"] = m
    if not cfg.get("api_key"):
        raise ApiError("请先填写 apifuli API key", 400)
    tmp = APIFULI_CFG + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(cfg, fh, ensure_ascii=False)
    os.chmod(tmp, 0o600)
    os.replace(tmp, APIFULI_CFG)
    os.chmod(APIFULI_CFG, 0o600)
    return apifuli_status()

def _apifuli_speed_one(model: str) -> dict:
    import time as _t
    t0 = _t.time(); first = None; chars = 0; routed = ""
    try:
        with _apifuli_http("/chat/completions", {"model": model, "stream": True, "max_tokens": 16,
                "messages": [{"role": "user", "content": "Reply with OK."}]}, timeout=45.0) as resp:
            for raw in resp:
                line = raw.decode("utf-8", "replace").strip()
                if not line.startswith("data:"):
                    continue
                body = line[5:].strip()
                if body == "[DONE]":
                    break
                try:
                    obj = json.loads(body)
                except Exception:
                    continue
                if obj.get("model"):
                    routed = str(obj.get("model"))
                delta = ((obj.get("choices") or [{}])[0].get("delta") or {})
                text = delta.get("content") or delta.get("reasoning_content") or ""
                if text:
                    if first is None:
                        first = _t.time() - t0
                    chars += len(str(text))
        total = _t.time() - t0
        return {"model": model, "routed_model": routed, "ok": first is not None, "ttft_ms": round(first * 1000) if first else None,
                "total_ms": round(total * 1000), "chars": chars, "tested_at": int(_t.time()),
                "error": "" if first is not None else "无内容返回"}
    except Exception as exc:
        return {"model": model, "routed_model": routed, "ok": False, "ttft_ms": None,
                "total_ms": round((_t.time() - t0) * 1000), "chars": chars, "tested_at": int(_t.time()),
                "error": f"{type(exc).__name__}: {str(exc)[:140]}"}

def apifuli_speedtest(models=None) -> dict:
    cfg = _apifuli_cfg()
    if not str(cfg.get("api_key") or "").strip():
        raise ApiError("请先填写 apifuli API key", 400)
    wanted = [str(m).strip() for m in (models or []) if str(m).strip()][:50]
    if not wanted:
        wanted = (apifuli_status(fetch_models=True).get("models") or [])[:50]
    if not wanted:
        raise ApiError("没有可测的模型，先拉取模型列表", 400)
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=4) as ex:
        results = list(ex.map(_apifuli_speed_one, wanted))
    results.sort(key=lambda r: (not r["ok"], r["ttft_ms"] or 10**9))
    import time as _t
    hist = _apifuli_speed_history()
    hist.append({"ts": int(_t.time()), "results": results})
    _apifuli_write_json(APIFULI_SPEED_HIST, hist[-30:])
    return {"ok": True, "results": results, "tested": len(results), "tested_at": int(_t.time())}

def models_switch(provider: object, effort: object, rpc: Callable[..., Any] | None = None,
                  model_id: object = "") -> dict:
    """POST /api/v2/models/switch：直接通过 FMBot /v1/models/switch 在线热切换。"""
    name = str(provider or "").strip()
    if not name:
        raise ApiError("缺少 provider（例如 agy-acp / fm-codex / deepseek-flash）")
    wanted_effort = str(effort or "").strip().lower()
    if wanted_effort and wanted_effort not in ("none", "minimal", "low", "medium", "high", "xhigh", "max"):
        raise ApiError("effort 只支持 none / minimal / low / medium / high / xhigh / max")
    wanted_model = str(model_id or "").strip()
    if name == "agy-acp" and wanted_effort in ("low", "medium", "high"):
        for _base in ("gemini-4-neon", "gemini-4-hydrogen"):
            if wanted_model == _base or wanted_model in (
                    f"{_base}-low", f"{_base}-medium", f"{_base}-high"):
                wanted_model = f"{_base}-{wanted_effort}"
                break
    bridge_model = ""
    bridge_effort = ""
    if name == "fm-codex":
        bridge_model = wanted_model if wanted_model.startswith("gpt-") else str(_codex_bridge_cfg().get("model") or "gpt-6.2-sol")
        bridge_effort = wanted_effort or "low"
        bridge_res = _fmbot_req(
            "POST", "/v1/models",
            {"action": "codex_bridge_set", "model": bridge_model, "effort": bridge_effort},
            timeout=10.0,
        )
        if not bridge_res.get("ok"):
            raise ApiError("Codex 桥模型切换失败：" + str(bridge_res.get("error") or "无响应"), 502)
        wanted_model = bridge_model
        wanted_effort = bridge_effort
    res = _fmbot_req(
        "POST",
        "/v1/models/switch",
        {"provider": name, "model_id": wanted_model, "effort": wanted_effort},
        timeout=120.0,
    )
    if not res.get("ok"):
        raise ApiError("在线切换模型失败：" + str(res.get("error") or "fmbot 无响应"), 502)
    return {
        "via": "fmbot",
        "provider": name,
        "primary_provider": res.get("primary_provider"),
        "selected_model": wanted_model or res.get("model_id") or "",
        "effort": wanted_effort or res.get("effort") or "",
        "restart_required": False,
        "applied": True,
        "note": f"已热切换至 {wanted_model or res.get('primary_provider')}（实时生效，无需重启）",
    }


# ── D. 群能力：代理 fm-domain /group-capability ────────────────────────
GROUP_CAPABILITIES: list[dict] = [
    {"id": "agent", "label": "AI Agent"},
    {"id": "library", "label": "文库"},
    {"id": "contest", "label": "赛文"},
    {"id": "ai_contest", "label": "AI 赛文"},
    {"id": "scores", "label": "成绩"},
    {"id": "recall", "label": "撤回"},
    {"id": "repeat", "label": "复读"},
    {"id": "poke", "label": "拍一拍"},
    {"id": "score_archive", "label": "成绩归档"},
]
GROUP_CAPABILITY_IDS = [item["id"] for item in GROUP_CAPABILITIES]
# B组伪能力：拟人（api_v2 内真切换）、发言白名单/存图（只读展示，写时明确报错说明）
GROUP_SWITCH_CATALOG = [
    {"id": "image_stash", "label": "存图", "writable": True,
     "note": "经 fmbot behavior/group 写 saved_image 开关，与群内「关闭存图/开启存图」同一状态"},
    {"id": "repeat", "label": "复读", "writable": True},
    {"id": "humanlike", "label": "拟人", "writable": True},
    {"id": "whitelist", "label": "发言白名单", "writable": True,
     "note": "经 fmbot behavior/group 写 active_groups 并持久化，关掉后 FM 在该群不发言"},
]


def group_capability_read(group_id: object, domain: Callable[..., Any] | None) -> dict:
    gid = str(group_id or "").strip()
    if not gid:
        raise ApiError("缺少 group_id（QQ 群号）")
    if not callable(domain):
        raise ApiError("domain 客户端未注入", 500)
    result = domain("/group-capability", urlencode({"group_id": gid}))
    if not isinstance(result, dict) or not result.get("ok"):
        error = str(result.get("error") or "") if isinstance(result, dict) else ""
        raise ApiError("读取群能力失败（fm-domain）：" + (error or "未知错误"), 502)
    data = result.get("data") if isinstance(result.get("data"), dict) else {}
    capabilities = data.get("capabilities") if isinstance(data.get("capabilities"), dict) else {}
    caps = {key: bool(capabilities.get(key, True)) for key in GROUP_CAPABILITY_IDS}
    _cfg = _fmbot_req("GET", "/v1/config", None, 4.0)
    _active = {str(x) for x in (_cfg.get("active_groups") or [])} if isinstance(_cfg, dict) else set()
    _beh = _fmbot_req("GET", "/v1/behavior/overview?group_id=" + gid, None, 6.0)
    _grp = _beh.get("group") if isinstance(_beh, dict) and isinstance(_beh.get("group"), dict) else {}
    switches = {
        "image_stash": {"enabled": bool(_grp.get("saved_image_enabled", True)),
                        "writable": True, "note": GROUP_SWITCH_CATALOG[0]["note"]},
        "repeat": {"enabled": caps.get("repeat", True), "writable": True},
        "humanlike": {"enabled": f"qq:group:{gid}" in set(humanlike_scopes()), "writable": True},
        "whitelist": {"enabled": gid in _active, "writable": True,
                      "note": GROUP_SWITCH_CATALOG[3]["note"]},
    }
    caps["humanlike"] = switches["humanlike"]["enabled"]
    return {
        "group_id": gid,
        "capabilities": caps,
        "switches": switches,
        "switch_catalog": GROUP_SWITCH_CATALOG,
        "raw": data,
        "catalog": GROUP_CAPABILITIES + [{"id": "humanlike", "label": "拟人"}],
        "source": "domain:/group-capability + humanlike scopes + fmbot active_groups",
    }


def group_capability_write(group_id: object, capability: object, enabled: object,
                           domain: Callable[..., Any] | None,
                           domain_post: Callable[..., Any] | None) -> dict:
    gid = str(group_id or "").strip()
    feature = str(capability or "").strip()
    if not gid:
        raise ApiError("缺少 group_id（QQ 群号）")
    if not isinstance(enabled, bool):
        raise ApiError("enabled 必须是布尔值 true/false")
    if feature == "humanlike":
        scope = f"qq:group:{gid}"
        scopes = [s for s in humanlike_scopes() if s != scope]
        if enabled:
            scopes.append(scope)
        humanlike_set_scopes(scopes)
        verified = (scope in set(humanlike_scopes())) == enabled
        return {"group_id": gid, "capability": feature, "enabled": enabled, "saved": True,
                "verified": verified, "readback": True, "source": "humanlike scopes",
                "note": "" if verified else "已写入但回读未确认，请刷新复查。"}
    if feature in ("image_stash", "whitelist"):
        _field = "saved_image_enabled" if feature == "image_stash" else "active"
        _res = _fmbot_req("POST", "/v1/behavior/group",
                          {"group_id": gid, _field: enabled}, 10.0)
        if not isinstance(_res, dict) or _res.get("ok") is False:
            raise ApiError("写入开关失败（fmbot behavior）："
                           + str((_res or {}).get("error") or "无响应"), 502)
        _grp = _res.get("group") if isinstance(_res.get("group"), dict) else {}
        _readback = _grp.get(_field)
        return {"group_id": gid, "capability": feature, "enabled": enabled, "saved": True,
                "verified": bool(_readback) == enabled, "readback": _readback is not None,
                "source": "fmbot behavior/group " + _field,
                "note": "" if bool(_readback) == enabled else "已写入但回读未确认，请刷新复查。"}
    if feature not in GROUP_CAPABILITY_IDS:
        raise ApiError("未知能力：%s（可用：%s）" % (feature, " / ".join(GROUP_CAPABILITY_IDS + ["humanlike"])), 400)
    if not callable(domain_post):
        raise ApiError("domain POST 客户端未注入", 500)
    result = domain_post("/group-capability", {"group_id": gid, "capability": feature, "enabled": enabled})
    if not isinstance(result, dict) or not result.get("ok"):
        error = str(result.get("error") or "") if isinstance(result, dict) else ""
        raise ApiError("写入群能力失败（fm-domain）：" + (error or "未知错误"), 502)
    readback_ok = False
    verified = False
    if callable(domain):
        check = domain("/group-capability", urlencode({"group_id": gid, "capability": feature}))
        if isinstance(check, dict) and check.get("ok"):
            readback_ok = True
            payload = check.get("data") if isinstance(check.get("data"), dict) else {}
            verified = bool(payload.get("enabled")) == enabled
    if not readback_ok:
        # 回读失败时退回全量能力表再看一次
        check_all = domain("/group-capability", urlencode({"group_id": gid})) if callable(domain) else None
        if isinstance(check_all, dict) and check_all.get("ok"):
            payload = check_all.get("data") if isinstance(check_all.get("data"), dict) else {}
            capabilities = payload.get("capabilities") if isinstance(payload.get("capabilities"), dict) else {}
            verified = bool(capabilities.get(feature)) == enabled
    return {
        "group_id": gid,
        "capability": feature,
        "enabled": enabled,
        "saved": True,
        "verified": verified,
        "response": result.get("data"),
        "readback": readback_ok,
        "source": "domain:/group-capability",
        "note": "" if verified else "domain 已接受写入，但回读未确认（可能被默认继承覆盖），请刷新复查。",
    }


# ── E. 运维监控增强：宿主机 ops-agent 扩展 op ─────────────────────────
# 说明：入队函数 _ops_enqueue(op, target, params) 在下面被统一扩展（见 v3 patch），
# 队列内容只允许 id/op/target/params 四个字段 + 简单标量参数。


def ops_request(op: object, params: object = None, timeout: float = 15.0,
                target: object = "") -> dict:
    """入队 + 等待结果；代理离线/超时/执行失败都转成带状态码的 ApiError。"""
    op_text = str(op or "").strip().lower()
    if op_text not in OPS_ALLOWED:
        raise ApiError("不允许的运维操作：" + op_text, 400)
    agent = _ops_agent_state()
    if not agent.get("online"):
        raise ApiError("宿主机运维代理离线（最后心跳 %s 秒前），无法执行 op=%s。"
                       % (agent.get("age_seconds"), op_text), 503)
    started = time.time()
    request_id = _ops_enqueue(op_text, target, params)
    results = _ops_wait([request_id], timeout=max(1.0, float(timeout)))
    result = results.get(request_id)
    elapsed_ms = round((time.time() - started) * 1000)
    if result is None:
        raise ApiError("宿主机运维代理 %.1fs 内未完成 op=%s（request_id=%s；可轮询 GET /api/v2/ops/result?request_id=%s）"
                       % (timeout, op_text, request_id, request_id), 504)
    if not result.get("ok"):
        error = str(result.get("error") or "")[:400]
        # v4：宿主机代理可以带 error_status（如 cron_set 固定 501），透传成对应 HTTP 状态。
        try:
            error_status = int(result.get("error_status") or 502)
        except (TypeError, ValueError):
            error_status = 502
        if error_status < 400 or error_status > 599:
            error_status = 502
        raise ApiError("运维操作 %s 失败：%s（request_id=%s）" % (op_text, error or "未知错误", request_id),
                       error_status)
    payload = result.get("result")
    return {
        "op": op_text,
        "request_id": request_id,
        "agent_online": True,
        "elapsed_ms": elapsed_ms,
        "duration_ms": result.get("duration_ms"),
        "started_at": result.get("started_at"),
        "finished_at": result.get("finished_at"),
        "agent": result.get("agent"),
        "result": payload if isinstance(payload, dict) else {"value": payload},
    }


def ops_result_view(request_id: object) -> dict:
    rid = str(request_id or "").strip()
    if not rid:
        raise ApiError("缺少 request_id")
    if not re.fullmatch(r"[0-9A-Za-z._-]{1,80}", rid):
        raise ApiError("request_id 格式不正确")
    result = _ops_result(rid)
    agent = _ops_agent_state()
    return {
        "request_id": rid,
        "done": result is not None,
        "ok": bool(result.get("ok")) if isinstance(result, dict) else None,
        "result": result,
        "agent_online": bool(agent.get("online")),
        "agent_age_seconds": agent.get("age_seconds"),
    }


def ops_logs(tail: object = 200, since: object = "") -> dict:
    """GET /api/v2/ops/logs：docker logs fm-cosmobot --tail/--since（经宿主机代理）。"""
    tail_n = _int_param(tail, 200, 1, LOG_TAIL_MAX)
    since_text = str(since or "").strip()
    if since_text and not re.fullmatch(r"[0-9A-Za-z:._+T-]{4,64}", since_text):
        raise ApiError("since 参数格式不正确（应为 docker 支持的 RFC3339 时间戳或 unix 秒）")
    out = ops_request("logs", {"tail": tail_n, "since": since_text}, timeout=45.0)
    payload = out.get("result") or {}
    lines = payload.get("lines") if isinstance(payload.get("lines"), list) else []
    return {
        "container": payload.get("container") or "fm-cosmobot",
        "tail": tail_n,
        "since": since_text,
        "lines": lines,
        "count": len(lines),
        "truncated": bool(payload.get("truncated")),
        "request_id": out.get("request_id"),
        "elapsed_ms": out.get("elapsed_ms"),
        "duration_ms": out.get("duration_ms"),
        "source": "host-ops-agent:docker logs",
    }


def ops_metrics() -> dict:
    """GET /api/v2/ops/metrics：宿主机负载/内存/磁盘/uptime + 容器 docker stats。"""
    out = ops_request("metrics", {}, timeout=45.0)
    payload = out.get("result") or {}
    return {
        "host": payload.get("host") or {},
        "docker": payload.get("docker") or {},
        "request_id": out.get("request_id"),
        "elapsed_ms": out.get("elapsed_ms"),
        "duration_ms": out.get("duration_ms"),
        "source": "host-ops-agent",
    }


def ops_images(live: bool = False) -> dict:
    """GET /api/v2/ops/images：镜像 tag/大小/创建时间。

    默认复用后台线程缓存的 docker 快照（docker images 全量枚举在这台机器上要 ~17s），
    live=true 时才现场让宿主机代理跑 images_detail。
    """
    if not live:
        with _OPS_SNAPSHOT_LOCK:
            snapshot = dict(_OPS_SNAPSHOT.get("data") or {})
            snapshot_at = float(_OPS_SNAPSHOT.get("at") or 0.0)
        images = snapshot.get("images") if isinstance(snapshot.get("images"), list) else []
        if images:
            return {
                "source": "host-ops-agent(cache)",
                "live": False,
                "images": images,
                "count": len(images),
                "stale_seconds": round(time.time() - snapshot_at, 1) if snapshot_at else None,
                "agent_online": snapshot.get("agent_online"),
                "note": "缓存快照；加 ?live=1 可现场重新采集（约数秒）。",
            }
        # 缓存还没就绪：触发后台采集但绝不阻塞 HTTP（docker images 首采约 20 秒）。
        _ensure_ops_worker()
        _OPS_WAKE.set()
        return {
            "source": "host-ops-agent(cache-warming)",
            "live": False,
            "images": [],
            "count": 0,
            "warming": True,
            "note": "镜像缓存首次采集约 20 秒，稍后刷新本接口；需要立即拿到结果可加 ?live=1。",
        }
    out = ops_request("images_detail", {}, timeout=90.0)
    payload = out.get("result") or {}
    images = payload.get("images") if isinstance(payload.get("images"), list) else []
    return {
        "source": "host-ops-agent:images_detail",
        "live": True,
        "images": images,
        "count": len(images),
        "request_id": out.get("request_id"),
        "elapsed_ms": out.get("elapsed_ms"),
        "duration_ms": out.get("duration_ms"),
        "note": "",
    }


def ops_cron() -> dict:
    """GET /api/v2/ops/cron：宿主机 crontab -l（只读）。"""
    out = ops_request("cron", {}, timeout=45.0)
    payload = out.get("result") or {}
    lines = payload.get("lines") if isinstance(payload.get("lines"), list) else []
    return {
        "lines": lines,
        "count": len(lines),
        "raw": payload.get("raw") or "",
        "request_id": out.get("request_id"),
        "elapsed_ms": out.get("elapsed_ms"),
        "source": "host-ops-agent:crontab -l",
        "note": "只读展示，后台不提供改 crontab 的接口。",
    }


def ops_rollback(image: object) -> dict:
    """POST /api/v2/ops/rollback：校验镜像存在后返回「受保护，需人工执行」的安全计划。

    不自动重建容器（会中断 QQ 会话/需要完整 run 参数），宿主机代理只做只读校验，
    返回当前容器参数 + 人工回滚步骤，避免后台一键搞挂 bot。
    """
    image_text = str(image or "").strip()
    if not re.fullmatch(r"fm-cosmobot:runtime-[A-Za-z0-9._-]{1,90}", image_text):
        raise ApiError("image 必须形如 fm-cosmobot:runtime-<tag>（只允许回滚到 runtime 镜像）")
    out = ops_request("rollback", {"image": image_text}, timeout=60.0)
    payload = out.get("result") or {}
    return {
        "image": image_text,
        "protected": bool(payload.get("protected", True)),
        "executed": bool(payload.get("executed", False)),
        "image_exists": bool(payload.get("image_exists")),
        "image_id": payload.get("image_id") or "",
        "image_created": payload.get("image_created") or "",
        "image_size": payload.get("image_size") or "",
        "current": payload.get("current") or {},
        "manual_steps": payload.get("manual_steps") or [],
        "request_id": out.get("request_id"),
        "elapsed_ms": out.get("elapsed_ms"),
        "note": payload.get("note") or "回滚受保护：自动重建容器会中断 QQ 会话，必须人工按步骤执行。",
    }


# ── F. 导出 CSV ────────────────────────────────────────────────────────
def export_chat_csv(days: object = 7, chat: object = "", limit_rows: int = CHAT_EXPORT_MAX_ROWS) -> Any:
    """GET /api/v2/export/chat：聊天记录 CSV（分页拼接，逐块 yield str）。"""
    days_value, since, _ = _day_window(_int_param(days, 7, 1, 90))
    chat_text = str(chat or "").strip()
    limit_rows = max(1, min(CHAT_EXPORT_MAX_ROWS, int(limit_rows)))
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")

    def flush() -> str:
        chunk = buffer.getvalue()
        buffer.seek(0)
        buffer.truncate(0)
        return chunk

    yield "\ufeff"
    writer.writerow(["id", "recorded_at_utc", "recorded_at_local", "chat_id", "chat_kind",
                     "sender_id", "sender_username", "is_bot", "text", "image_urls"])
    yield flush()
    emitted = 0
    cursor = 0
    while emitted < limit_rows:
        sql = ("SELECT id, recorded_at, chat_id, kind_key, sender_id, sender_username, is_bot, "
               "body_text, image_urls FROM chat_log INDEXED BY ix_chat_log_recorded_at WHERE id > ? AND recorded_at >= ?")
        params: list[Any] = [cursor, since]
        if chat_text:
            sql += " AND CAST(chat_id AS TEXT) = ?"
            params.append(chat_text)
        sql += " ORDER BY id ASC LIMIT 2000"
        rows = _query(sql, tuple(params))
        if not rows:
            break
        for row in rows:
            cursor = max(cursor, int(row.get("id") or 0))
            writer.writerow([
                int(row.get("id") or 0),
                str(row.get("recorded_at") or "")[:19],
                _local_time(row.get("recorded_at")),
                str(row.get("chat_id") or ""),
                str(row.get("kind_key") or ""),
                str(row.get("sender_id") or ""),
                str(row.get("sender_username") or ""),
                1 if row.get("is_bot") else 0,
                str(row.get("body_text") or ""),
                str(row.get("image_urls") or ""),
            ])
            emitted += 1
            if emitted >= limit_rows:
                break
        yield flush()
        if len(rows) < 2000:
            break


def export_audit_csv(audit_items: list[dict], days: object = 7) -> Any:
    """GET /api/v2/export/audit：后台审计日志 CSV（最近审计窗口）。"""
    days_value = _int_param(days, 7, 1, 365)
    since = time.time() - days_value * 86400
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    yield "\ufeff"
    writer.writerow(["at_epoch", "at_local", "action", "collection", "item_id", "actor"])
    yield buffer.getvalue()
    buffer.seek(0)
    buffer.truncate(0)
    count = 0
    for item in reversed(audit_items or []):
        try:
            at = float(item.get("at") or 0)
        except (TypeError, ValueError):
            at = 0.0
        if at < since:
            continue
        writer.writerow([int(at), time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(at)),
                         str(item.get("action") or ""), str(item.get("collection") or ""),
                         str(item.get("item_id") or ""), str(item.get("actor") or "")])
        count += 1
        if count % 200 == 0:
            yield buffer.getvalue()
            buffer.seek(0)
            buffer.truncate(0)
    yield buffer.getvalue()


# ── G. 备份：/api/v2/backup/list · /api/v2/backup/create ───────────────
def _human_size(size: object) -> str:
    try:
        value = float(size)
    except (TypeError, ValueError):
        return "-"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return ("%.0f %s" if unit == "B" else "%.1f %s") % (value, unit)
        value /= 1024.0
    return "-"


def _verify_sqlite_file(path: str) -> dict:
    result = {"ok": False, "error": "", "quick_check": "", "tables": [], "table_count": 0}
    try:
        connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=15)
        try:
            quick = connection.execute("PRAGMA quick_check").fetchone()
            result["quick_check"] = str(quick[0]) if quick else ""
            tables = [str(row[0]) for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name").fetchall()]
            result["tables"] = tables
            result["table_count"] = len(tables)
            result["ok"] = result["quick_check"] == "ok"
            if not result["ok"]:
                result["error"] = "quick_check=" + result["quick_check"]
        finally:
            connection.close()
    except sqlite3.Error as exc:
        result["error"] = str(exc)
    return result


def _prune_dir_backups(prefix: str, keep: int, keep_name: str = "") -> list[str]:
    """按 mtime 保留最近 keep 个 <prefix>*.sqlite3，其它删除；返回被删文件名。"""
    try:
        names = [name for name in os.listdir(BACKUP_DIR)
                 if name.startswith(prefix) and name.endswith(".sqlite3")]
    except OSError:
        return []
    items = []
    for name in names:
        path = os.path.join(BACKUP_DIR, name)
        try:
            items.append((os.path.getmtime(path), name))
        except OSError:
            continue
    items.sort(reverse=True)
    pruned = []
    for _mtime, name in items[max(0, keep):]:
        if name == keep_name:
            continue
        try:
            os.unlink(os.path.join(BACKUP_DIR, name))
            pruned.append(name)
        except OSError:
            continue
    return pruned


def backup_list() -> dict:
    """GET /api/v2/backup/list：/data/backups/*.sqlite3 列表 + 剩余空间。"""
    items = []
    try:
        names = os.listdir(BACKUP_DIR)
    except OSError:
        names = []
    now = time.time()
    for name in names:
        if not name.endswith((".sqlite3", ".db")):
            continue
        path = os.path.join(BACKUP_DIR, name)
        try:
            stat = os.stat(path)
        except OSError:
            continue
        database = "bot" if name.startswith(("fmbot-", "cosmobot")) else "domain" if name.startswith("fm-domain") else "other"
        items.append({
            "file": name,
            "path": path,
            "db": database,
            "size": stat.st_size,
            "size_human": _human_size(stat.st_size),
            "mtime": int(stat.st_mtime),
            "mtime_text": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(stat.st_mtime)),
            "age_seconds": int(now - stat.st_mtime),
        })
    items.sort(key=lambda item: item["mtime"], reverse=True)
    try:
        os.makedirs(BACKUP_DIR, exist_ok=True)
        usage = shutil.disk_usage(BACKUP_DIR)
        free = usage.free
        total = usage.total
    except OSError:
        free = total = 0
    return {
        "dir": BACKUP_DIR,
        "backups": items,
        "count": len(items),
        "total_size": sum(item["size"] for item in items),
        "total_size_human": _human_size(sum(item["size"] for item in items)),
        "free_bytes": free,
        "free_human": _human_size(free),
        "disk_total_human": _human_size(total),
        "note": "bot 备份在后台容器内直接用 sqlite3 在线备份；domain 备份由宿主机 ops-agent 完成（容器里看不到 domain 数据目录）。",
    }


def backup_create_bot(actor: str = "admin") -> dict:
    """POST /api/v2/backup/create {db:"bot"}：sqlite3 在线备份 + quick_check 校验。"""
    try:
        os.makedirs(BACKUP_DIR, exist_ok=True)
    except OSError as exc:
        raise ApiError("无法创建备份目录 " + BACKUP_DIR + "：" + str(exc), 500)
    use_active = os.path.isfile(ACTIVE_BOT_DB)
    src_db = ACTIVE_BOT_DB if use_active else BOT_DB
    prefix = "fmbot-" if use_active else "cosmobot-"
    try:
        source_size = os.path.getsize(src_db)
        free = shutil.disk_usage(BACKUP_DIR).free
    except OSError as exc:
        raise ApiError("读取数据库/磁盘信息失败：" + str(exc), 500)
    if free < source_size * 1.3 + 50 * 1024 * 1024:
        raise ApiError("磁盘剩余空间不足：%s，备份需要约 %s" % (_human_size(free), _human_size(source_size * 1.3)), 507)
    name = prefix + _stamp() + ".sqlite3"
    path = os.path.join(BACKUP_DIR, name)
    started = time.time()
    try:
        source = _open_sqlite_ro_compat(src_db, timeout=30) if use_active else _bot_db()
        try:
            target = sqlite3.connect(path, timeout=30)
            try:
                source.backup(target, pages=8192, sleep=0.001)
            finally:
                target.close()
        finally:
            source.close()
    except sqlite3.Error as exc:
        try:
            os.unlink(path)
        except OSError:
            pass
        raise ApiError("bot 数据库备份失败：" + str(exc), 500)
    size = os.path.getsize(path)
    verify = _verify_sqlite_file(path)
    if not verify["ok"]:
        raise ApiError("备份文件校验失败：%s（文件保留：%s）" % (verify.get("error") or "未知", path), 500)
    pruned = _prune_dir_backups(prefix, 5, keep_name=name)
    return {
        "db": "bot",
        "source": src_db,
        "path": path,
        "file": name,
        "size": size,
        "size_human": _human_size(size),
        "source_size": source_size,
        "duration_ms": round((time.time() - started) * 1000),
        "verify": verify,
        "verified": True,
        "pruned": pruned,
        "keep": 5,
        "note": "在线备份（sqlite3 backup API），已 quick_check 校验；超过 5 份的旧 bot 备份已自动清理。",
    }


def backup_create_domain(actor: str = "admin") -> dict:
    """POST /api/v2/backup/create {db:"domain"}：经宿主机代理备份 /opt/fm-domain/data/fm-domain.sqlite3。"""
    out = ops_request("backup_domain", {}, timeout=180.0)
    payload = out.get("result") or {}
    if not payload.get("file"):
        raise ApiError("domain 备份未返回文件信息", 500)
    file_name = str(payload.get("file") or "")
    return {
        "db": "domain",
        "source": payload.get("source") or "/opt/fm-domain/data/fm-domain.sqlite3",
        "path": os.path.join(BACKUP_DIR, file_name),
        "host_path": payload.get("path") or "",
        "file": file_name,
        "size": payload.get("size") or 0,
        "size_human": payload.get("size_human") or _human_size(payload.get("size")),
        "duration_ms": payload.get("duration_ms"),
        "verify": payload.get("verify") or {},
        "verified": bool(payload.get("verified")),
        "pruned": payload.get("pruned") or [],
        "keep": 3,
        "request_id": out.get("request_id"),
        "elapsed_ms": out.get("elapsed_ms"),
        "note": "domain 备份由宿主机 root cron 代理执行（后台容器没有 domain 数据目录），已 quick_check 校验。",
    }


def backup_create_all(actor: str = "admin") -> dict:
    """POST /api/v2/backup/create {db:"all"}：bot + domain 串行备份，任一失败明确报错并保留已完成份。"""
    results = {}
    errors = {}
    for key, func in (("bot", backup_create_bot), ("domain", backup_create_domain)):
        try:
            results[key] = func(actor)
        except Exception as exc:  # ApiError 或其它，汇总后统一抛
            errors[key] = str(exc)
    if errors:
        done = "、".join(results.keys()) or "无"
        raise ApiError("备份部分失败（已完成：%s）：%s" % (done, "；".join(f"{k}: {v}" for k, v in errors.items())), 500)
    return {
        "db": "all",
        "file": results["domain"].get("file") or results["bot"].get("file") or "",
        "bot": results["bot"],
        "domain": results["domain"],
        "verified": bool(results["bot"].get("verified") and results["domain"].get("verified")),
        "note": "bot 与 domain 均已在线备份并 quick_check 校验。",
    }


# ── H. 自检矩阵内部项（HTTP 自检在 app.py 里做，这样每项都有真实 HTTP 状态码）──
def selftest_internal(domain: Callable[..., Any] | None, rpc: Callable[..., Any] | None) -> list[dict]:
    checks: list[dict] = []

    def run(name: str, fn: Callable[[], Any], required: bool = True) -> None:
        started = time.monotonic()
        detail: Any = None
        error = ""
        ok = False
        try:
            detail = fn()
            ok = True
        except Exception as exc:  # noqa: BLE001
            error = str(exc)[:400]
        checks.append({
            "name": name,
            "kind": "internal",
            "method": "INTERNAL",
            "path": "",
            "http_status": None,
            "ms": round((time.monotonic() - started) * 1000, 1),
            "ok": ok,
            "level": "ok" if ok else ("fail" if required else "warn"),
            "required": required,
            "error": error,
            "detail": detail,
        })

    def sqlite_count(table: str) -> dict:
        rows = _query(f"SELECT COUNT(*) n FROM {table}")
        if not rows:
            raise RuntimeError("查询失败（表不存在或数据库不可读）：" + table)
        return {"table": table, "rows": int(rows[0]["n"])}

    run("sqlite:chat_log", lambda: sqlite_count("chat_log"))
    run("sqlite:audit_log", lambda: sqlite_count("audit_log"))
    run("sqlite:scheduled_messages", lambda: sqlite_count("scheduled_messages"))
    run("sqlite:media_files", lambda: sqlite_count("media_files"))

    def check_config() -> dict:
        parsed, error = _config_parsed()
        if parsed is None:
            raise RuntimeError(error or "解析失败")
        llm = parsed.get("llm") if isinstance(parsed.get("llm"), dict) else {}
        return {"path": CONFIG_TOML_PATH, "top_sections": sorted(parsed.keys()),
                "chat_providers": sorted((llm.get("chat_provider") or {}).keys()),
                "bytes": os.path.getsize(CONFIG_TOML_PATH)}

    run("runtime:config.toml", check_config)

    def check_memory() -> dict:
        total = 0
        directories = 0
        for _root, dirs, files in os.walk(MEMORY_ROOT):
            dirs[:] = [name for name in dirs if name not in (".git", "__pycache__")]
            directories += len(dirs)
            total += len(files)
            if total > 50000:
                break
        if total == 0:
            raise RuntimeError("memory 目录里没有文件：" + MEMORY_ROOT)
        return {"root": MEMORY_ROOT, "files": total, "dirs": directories}

    run("runtime:memory", check_memory)

    def check_runtime_writes() -> dict:
        probe = os.path.join(RUNTIME, ".fm-admin-selftest-" + secrets.token_hex(4))
        try:
            with open(probe, "w", encoding="utf-8") as handle:
                handle.write("ok")
            os.unlink(probe)
        except OSError as exc:
            raise RuntimeError("/runtime 不可写：" + str(exc))
        return {"path": RUNTIME, "writable": True}

    run("runtime:write", check_runtime_writes, required=False)

    def check_ops_agent() -> dict:
        agent = _ops_agent_state()
        if not agent.get("online"):
            raise RuntimeError("宿主机运维代理离线：最后心跳 %s 秒前" % agent.get("age_seconds"))
        return {"online": True, "age_seconds": agent.get("age_seconds"),
                "updated_at": agent.get("updated_at"),
                "updated_at_text": agent.get("updated_at_text"),
                "started_at_text": agent.get("started_at_text"),
                "online_ttl_seconds": agent.get("online_ttl_seconds", OPS_AGENT_ONLINE_TTL),
                "version": agent.get("version"), "mode": agent.get("mode"),
                "scans": agent.get("scans"), "allowed_ops": agent.get("allowed_ops")}

    run("ops:agent-heartbeat", check_ops_agent)

    def check_ops_queue() -> dict:
        probe = os.path.join(OPS_QUEUE, ".selftest-" + secrets.token_hex(4))
        try:
            os.makedirs(OPS_QUEUE, exist_ok=True)
            with open(probe, "w", encoding="utf-8") as handle:
                handle.write("ok")
            os.unlink(probe)
        except OSError as exc:
            raise RuntimeError("运维队列不可写：" + str(exc))
        return {"queue": OPS_QUEUE, "results": OPS_RESULTS, "writable": True}

    run("ops:queue-writable", check_ops_queue)

    def check_ops_result_dir() -> dict:
        try:
            names = [name for name in os.listdir(OPS_RESULTS) if name.endswith(".json")]
        except OSError as exc:
            raise RuntimeError("读运维结果目录失败：" + str(exc))
        return {"results": OPS_RESULTS, "json_files": len(names)}

    run("ops:results", check_ops_result_dir, required=False)

    def check_backup_dir() -> dict:
        try:
            os.makedirs(BACKUP_DIR, exist_ok=True)
            usage = shutil.disk_usage(BACKUP_DIR)
            probe = os.path.join(BACKUP_DIR, ".selftest-" + secrets.token_hex(4))
            with open(probe, "w", encoding="utf-8") as handle:
                handle.write("ok")
            os.unlink(probe)
        except OSError as exc:
            raise RuntimeError("备份目录不可写：" + str(exc))
        return {"dir": BACKUP_DIR, "free_human": _human_size(usage.free), "writable": True}

    run("backup:dir-writable", check_backup_dir)

    def check_auth_file() -> dict:
        # 不 import app（app.py 以 __main__ 运行，重复 import 会造出第二个模块实例）；
        # 直接按环境变量推导 auth.json 路径读脱敏统计。
        state_path = os.environ.get("FM_ADMIN_STATE", "/data/fm-admin-state.json")
        auth_path = os.environ.get("FM_ADMIN_AUTH") or os.path.join(os.path.dirname(state_path), "auth.json")
        try:
            with open(auth_path, "r", encoding="utf-8") as handle:
                auth = json.load(handle)
        except (OSError, ValueError) as exc:
            raise RuntimeError("读取 auth.json 失败：" + str(exc))
        tokens = auth.get("tokens") or [] if isinstance(auth, dict) else []
        return {"path": auth_path, "token_count": len(tokens),
                "enabled_tokens": sum(1 for token in tokens if isinstance(token, dict) and token.get("enabled", True)),
                "admin_tokens": sum(1 for token in tokens if isinstance(token, dict)
                                    and token.get("is_admin") and token.get("enabled", True))}

    run("security:auth-file", check_auth_file, required=False)

    if callable(rpc):
        def check_rpc_snapshot() -> dict:
            result = rpc("config.snapshot")
            if not isinstance(result, dict) or not result.get("ok"):
                error = str(result.get("error") or "") if isinstance(result, dict) else ""
                raise RuntimeError("RPC config.snapshot 失败：" + (error or "未知"))
            data = result.get("data") if isinstance(result.get("data"), dict) else {}
            return {"models": len(data.get("models") or []),
                    "image_models": len(data.get("image_models") or []),
                    "triggers": len(data.get("triggers") or [])}

        run("rpc:config.snapshot", check_rpc_snapshot)

        def check_rpc_model() -> dict:
            result = rpc("config.model", {"action": "status"})
            if not isinstance(result, dict) or not result.get("ok"):
                error = str(result.get("error") or "") if isinstance(result, dict) else ""
                raise RuntimeError("RPC config.model status 失败：" + (error or "未知"))
            data = result.get("data") if isinstance(result.get("data"), dict) else {}
            models = data.get("models") if isinstance(data.get("models"), list) else []
            return {"models": len(models),
                    "current": next((item.get("provider") for item in models if item.get("current")), "")}

        run("rpc:config.model", check_rpc_model)

    if callable(domain):
        def domain_health() -> dict:
            result = domain("/health")
            if not isinstance(result, dict) or not result.get("ok"):
                raise RuntimeError(str(result.get("error") or "domain /health 失败"))
            return {"data": result.get("data")}

        run("domain:/health", domain_health)

        def domain_stats() -> dict:
            result = domain("/stats")
            if not isinstance(result, dict) or not result.get("ok"):
                raise RuntimeError(str(result.get("error") or "domain /stats 失败"))
            data = result.get("data") if isinstance(result.get("data"), dict) else {}
            return {key: data.get(key) for key in ("groups", "library_texts", "contest_texts", "score_records") if key in data}

        run("domain:/stats", domain_stats)

        def domain_groups() -> dict:
            result = domain("/groups")
            if not isinstance(result, dict) or not result.get("ok"):
                raise RuntimeError(str(result.get("error") or "domain /groups 失败"))
            data = result.get("data")
            groups = data if isinstance(data, list) else []
            return {"groups": len(groups)}

        run("domain:/groups", domain_groups)

        def domain_capability() -> dict:
            result = domain("/group-capability", urlencode({"group_id": "20001"}))
            if not isinstance(result, dict) or not result.get("ok"):
                raise RuntimeError(str(result.get("error") or "domain /group-capability 失败"))
            data = result.get("data") if isinstance(result.get("data"), dict) else {}
            capabilities = data.get("capabilities") if isinstance(data.get("capabilities"), dict) else {}
            return {"group_id": data.get("group_id"), "capabilities": len(capabilities)}

        run("domain:/group-capability", domain_capability)

        def domain_archive() -> dict:
            result = domain("/archive/status")
            if not isinstance(result, dict) or not result.get("ok"):
                raise RuntimeError(str(result.get("error") or "domain /archive/status 失败"))
            data = result.get("data") if isinstance(result.get("data"), dict) else {}
            return {"status": data.get("status"), "sources": len(data.get("sources") or {})}

        run("domain:/archive/status", domain_archive)

        def domain_library() -> dict:
            result = domain("/library/search", urlencode({"q": "", "limit": 2}))
            if not isinstance(result, dict) or not result.get("ok"):
                raise RuntimeError(str(result.get("error") or "domain /library/search 失败"))
            data = result.get("data")
            return {"rows": len(data) if isinstance(data, list) else 0}

        run("domain:/library/search", domain_library)

        def domain_contest() -> dict:
            result = domain("/contest/search", urlencode({"q": "", "limit": 2}))
            if not isinstance(result, dict) or not result.get("ok"):
                raise RuntimeError(str(result.get("error") or "domain /contest/search 失败"))
            data = result.get("data")
            return {"rows": len(data) if isinstance(data, list) else 0}

        run("domain:/contest/search", domain_contest)

        def domain_scores() -> dict:
            result = domain("/scores", urlencode({"limit": 2}))
            if not isinstance(result, dict) or not result.get("ok"):
                raise RuntimeError(str(result.get("error") or "domain /scores 失败"))
            data = result.get("data")
            return {"rows": len(data) if isinstance(data, list) else 0}

        run("domain:/scores", domain_scores)

        # 领域侧新接口（domain-api 已在 2026-11-15 上线；/version、/contests/list、
        # /library/list、/typing/summary、/reports/daily 视为必需项，chart-data 仍可选）。
        optional_domain = [
            ("domain:/version", "/version", "", True),
            ("domain:/contests/list", "/contests/list", "", True),
            ("domain:/library/list", "/library/list", urlencode({"limit": 2}), True),
            ("domain:/typing/summary", "/typing/summary", urlencode({"days": 7}), True),
            ("domain:/reports/daily", "/reports/daily", "", True),
            ("domain:/contest/chart-data", "/contest/chart-data", urlencode({"contest": "HB", "days": 7}), False),
        ]
        for name, path, query, required_flag in optional_domain:
            def optional_probe(path: str = path, query: str = query) -> dict:
                result = domain(path, query)
                if not isinstance(result, dict) or not result.get("ok"):
                    raise RuntimeError(str(result.get("error") or ("domain %s 失败" % path)))
                data = result.get("data")
                if isinstance(data, dict) and data.get("error") == "not found":
                    raise RuntimeError("domain 尚未实现该接口（其他线在补）")
                return {"path": path, "type": type(data).__name__,
                        "size": len(data) if isinstance(data, (list, dict)) else None}
            run(name, optional_probe, required=required_flag)

    return checks


# ── I. 通用只读 domain 代理（app.py 里做路径白名单 + query 透传）─────────
DOMAIN_PROXY_ALLOW = (
    "/novel/", "/contests/", "/contest/", "/library/", "/typing/", "/reports/",
    "/groups", "/group-state", "/group-capability", "/scores", "/stats",
    "/archive/", "/health", "/version", "/recalls", "/competition/", "/analysis/",
    "/ai-contest/", "/repeat-follow/", "/bot-guard/", "/recent_messages",
)


# ── v3 ROUTES 注册（真正分派在 app.py handle_api_v2，这里同步登记便于查表）──
ROUTES: dict[str, Callable[..., dict]] = {
    # v2（保留）
    "overview": overview,
    "humanlike": humanlike_state,
    "members": member_search,
    "messages": message_search,
    "tools/audit": tools_audit,
    "tools/stats": tools_stats,
    "tools/catalog": tools_catalog,
    "charts/messages": charts_messages,
    "charts/tools": charts_tools,
    "top/groups": top_groups,
    "groups": groups_overview,
    "group": group_detail,
    "triggers": triggers_get,
    "triggers/set": triggers_set,
    "persona": persona_read,
    "scheduled": scheduled_list,
    "scheduled/cancel": scheduled_cancel,
    "members/profile": member_profile,
    "deploy/status": deploy_status,
    "deploy/act": deploy_act,
    "novels": novels,
    "novel": novel_detail,
    "browse/tables": browse_tables,
    "members/all": all_members,
    "actions": action_catalog,
    # v3 新增（GET 读取器；写操作在 app.py 分派里单独接）
    "config/toml": config_toml_read,
    "memory/tree": memory_tree,
    "memory/file": memory_file_read,
    "models": models_overview,
    "group/capability": group_capability_read,
    "ops/logs": ops_logs,
    "ops/metrics": ops_metrics,
    "ops/images": ops_images,
    "ops/cron": ops_cron,
    "ops/result": ops_result_view,
    "backup/list": backup_list,
    "selftest": selftest_internal,
}

def _mask_secret_values(value):
    """把 config 里的 api_key/token/secret 打成 ***masked***（2026-11-15 QA P1）。"""
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            if isinstance(item, (dict, list)):
                out[key] = _mask_secret_values(item)
            elif isinstance(item, str) and not any(safe in str(key).lower() for safe in ("ktokens", "max_tokens", "token_limit", "compaction_threshold")) and any(hint in str(key).lower() for hint in ("api_key", "apikey", "token", "secret", "password")):
                out[key] = "***masked***"
            else:
                out[key] = item
        return out
    if isinstance(value, list):
        return [_mask_secret_values(item) for item in value]
    return value


# ── apifuli 夜间免费任务 ──────────────────────────────────────────────
APIFULI_NIGHTLY = "/data/apifuli-nightly.json"
APIFULI_NIGHTLY_SW = "/data/apifuli-nightly-switches.json"
APIFULI_NIGHTLY_TRIGGER = "/data/apifuli-nightly-trigger"

def apifuli_nightly_status() -> dict:
    sw = {"memory": True, "compress": True, "diagnose": True, "qc": True, "code_review": True, "image_tag": True, "typing_gen": True, "scout_audit": True, "daily_copy": True, "search_compress": True}
    try: sw.update(_apifuli_read_json(APIFULI_NIGHTLY_SW, {}))
    except Exception: pass
    data = _apifuli_read_json(APIFULI_NIGHTLY, {})
    return {"ok": True, "switches": sw, "latest": data.get("latest"),
            "history": (data.get("history") or [])[-7:], "schedule": "每天 03:40"}

def apifuli_nightly_update(payload) -> dict:
    if isinstance(payload, dict) and isinstance(payload.get("switches"), dict):
        sw = {"memory": True, "compress": True, "diagnose": True, "qc": True, "code_review": True, "image_tag": True, "typing_gen": True, "scout_audit": True, "daily_copy": True, "search_compress": True}
        for k in sw:
            if k in payload["switches"]:
                sw[k] = bool(payload["switches"][k])
        _apifuli_write_json(APIFULI_NIGHTLY_SW, sw)
    if isinstance(payload, dict) and payload.get("run_now"):
        with open(APIFULI_NIGHTLY_TRIGGER, "w") as f:
            f.write("run")
    return apifuli_nightly_status()


def _open_sqlite_ro_compat(db_path: str, timeout: float = 10.0) -> sqlite3.Connection:
    """Open SQLite read-only, falling back to immutable=1 when directory is mounted read-only (WAL)."""
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=timeout)
        conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
        return conn
    except sqlite3.OperationalError:
        return sqlite3.connect(f"file:{db_path}?mode=ro&immutable=1", uri=True, timeout=timeout)


def ops_audit_summary() -> dict:
    """GET /api/v2/ops/audit：每日自查简报 + 哨兵告警 + 近 24h 工具报错与慢对话。"""
    now = time.time()
    since = now - 86400
    audit_md = ""
    audit_mtime = 0
    try:
        if os.path.isfile(DAILY_AUDIT_PATH):
            with open(DAILY_AUDIT_PATH, encoding="utf-8", errors="ignore") as f:
                audit_md = f.read(16000)
            audit_mtime = int(os.path.getmtime(DAILY_AUDIT_PATH))
    except OSError:
        pass

    sentinel_alerts: list[dict] = []
    sentinel_ok = False
    try:
        from urllib.request import urlopen as _uopen
        with _uopen("http://172.20.0.1:18788/sentinel", timeout=2.5) as resp:
            sj = json.loads(resp.read().decode("utf-8", errors="ignore") or "{}")
        if isinstance(sj, dict):
            sentinel_ok = True
            act = sj.get("active") if isinstance(sj.get("active"), dict) else {}
            for k, v in act.items():
                if isinstance(v, dict):
                    ts_v = int(v.get("ts") or 0)
                    sentinel_alerts.append({
                        "key": str(k),
                        "msg": str(v.get("msg") or k),
                        "ts": ts_v,
                        "ts_text": time.strftime("%Y-%m-%d %H:%M", time.localtime(ts_v)) if ts_v else "",
                    })
    except Exception:
        sentinel_ok = False

    stats: dict = {
        "reply_count_24h": 0,
        "avg_ms_24h": 0,
        "tool_total_24h": 0,
        "tool_failed_24h": 0,
        "tool_errors_top": [],
        "slow_traces": [],
        "db_ok": False,
    }
    if os.path.isfile(ACTIVE_BOT_DB):
        try:
            conn = _open_sqlite_ro_compat(ACTIVE_BOT_DB, timeout=5)
            try:
                row = conn.execute(
                    "SELECT COUNT(*), AVG(duration_ms) FROM traces WHERE created_at >= ?",
                    (since,),
                ).fetchone()
                stats["reply_count_24h"] = int(row[0] or 0)
                stats["avg_ms_24h"] = int(round(row[1] or 0))
                trow = conn.execute(
                    "SELECT COUNT(*), SUM(CASE WHEN ok=0 THEN 1 ELSE 0 END) FROM tool_calls WHERE created_at >= ?",
                    (since,),
                ).fetchone()
                stats["tool_total_24h"] = int(trow[0] or 0)
                stats["tool_failed_24h"] = int(trow[1] or 0)
                errs = conn.execute(
                    "SELECT tool, COUNT(*) AS cnt, MAX(error) FROM tool_calls "
                    "WHERE created_at >= ? AND ok=0 GROUP BY tool ORDER BY cnt DESC LIMIT 5",
                    (since,),
                ).fetchall()
                stats["tool_errors_top"] = [
                    {"tool": str(r[0]), "count": int(r[1]), "sample_error": str(r[2] or "")[:160]}
                    for r in errs
                ]
                slows = conn.execute(
                    "SELECT created_at, sender_name, prompt, provider, duration_ms FROM traces "
                    "WHERE created_at >= ? AND duration_ms >= 25000 ORDER BY duration_ms DESC LIMIT 5",
                    (since,),
                ).fetchall()
                stats["slow_traces"] = [
                    {
                        "at": int(r[0] or 0),
                        "at_text": time.strftime("%m-%d %H:%M", time.localtime(float(r[0] or 0))),
                        "sender": str(r[1] or ""),
                        "prompt": str(r[2] or "").replace("\n", " ")[:60],
                        "provider": str(r[3] or ""),
                        "duration_ms": int(r[4] or 0),
                    }
                    for r in slows
                ]
                stats["db_ok"] = True
            finally:
                conn.close()
        except Exception as exc:
            stats["db_error"] = str(exc)[:140]

    return {
        "ok": True,
        "audit_markdown": audit_md,
        "audit_updated_at": audit_mtime,
        "audit_updated_text": time.strftime("%Y-%m-%d %H:%M", time.localtime(audit_mtime)) if audit_mtime else "",
        "sentinel_ok": sentinel_ok,
        "sentinel_alerts": sentinel_alerts,
        **stats,
    }
