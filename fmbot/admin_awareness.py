"""Admin-backend awareness for FM.

The FM Control backend is mostly a window over fmbot's own store, plus a
small amount of backend-only state (audit log, recent errors, pinned/muted
UI state, admin-direct sent messages) in /opt/fm-admin/data. This module
reads both (read-only, cached) so the model can answer "后台现在什么情况"
instead of pleading ignorance.

Privacy tiers:
- owner in a private chat: full picture (pending reviews, audit, UI state,
  selected model, service health).
- anyone in a group / non-owner: safe subset only (today's activity,
  watch/schedule counts, coarse health). Never audit, UI state, quota,
  error details, or anything credential-shaped.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
import time
from urllib.request import Request, urlopen
from datetime import datetime, timedelta, timezone
from pathlib import Path

CST = timezone(timedelta(hours=8))
ADMIN_STATE_PATH = Path(os.environ.get("FM_ADMIN_STATE", "/opt/fm-admin/data/fm-admin-state.json"))
ADMIN_SENT_PATH = Path(os.environ.get("FM_ADMIN_SENT", "/opt/fm-admin/data/admin-sent-messages.json"))

_cache_lock = threading.Lock()
_file_cache: dict[str, tuple[float, float, object]] = {}
_health_cache: tuple[float, dict] = (0.0, {})

_SECRET_RE = re.compile(
    r"(?i)(token|password|passwd|secret|api[_-]?key|authorization|cookie|session)"
    r"(\s*[:=]\s*|\s+)\S+"
)
_LONG_HEX_RE = re.compile(r"\b[0-9a-fA-F]{24,}\b")


def sanitize(text: object, limit: int = 120) -> str:
    s = str(text or "")
    s = _SECRET_RE.sub(r"\1\2[已脱敏]", s)
    s = _LONG_HEX_RE.sub("[已脱敏]", s)
    return s[:limit]


def _load_json_cached(path: Path, ttl: float = 20.0):
    now = time.time()
    key = str(path)
    with _cache_lock:
        hit = _file_cache.get(key)
        if hit and now - hit[0] < ttl:
            return hit[2]
    data = None
    try:
        mtime = path.stat().st_mtime
        with _cache_lock:
            hit = _file_cache.get(key)
            if hit and hit[1] == mtime:
                _file_cache[key] = (now, mtime, hit[2])
                return hit[2]
        data = json.loads(path.read_text(encoding="utf-8", errors="ignore"))
    except Exception:
        data = None
    with _cache_lock:
        _file_cache[key] = (now, 0.0, data)
    return data


def _today_bounds(now: float | None = None) -> tuple[float, float]:
    dt = datetime.fromtimestamp(now or time.time(), CST)
    start = dt.replace(hour=0, minute=0, second=0, microsecond=0)
    return start.timestamp(), (start + timedelta(days=1)).timestamp()


def _fmt_ts(ts: float) -> str:
    try:
        return datetime.fromtimestamp(float(ts), CST).strftime("%m-%d %H:%M")
    except Exception:
        return ""


def _parse_ts(value: object) -> float:
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return datetime.fromisoformat(str(value or "").replace("Z", "+00:00")).timestamp()
    except Exception:
        return 0.0


_counts_cache: tuple[float, float, str, dict] = (0.0, 0.0, "", {})

def _db_counts(store, start: float, end: float) -> dict:
    global _counts_cache
    now = time.time()
    _db_key = str(getattr(store, "db_path", id(store)))
    if _counts_cache[3] and _counts_cache[1] == start and _counts_cache[2] == _db_key and now - _counts_cache[0] < 15:
        return dict(_counts_cache[3])
    out: dict = {}
    try:
        with store._conn_ro() as c:
            def one(sql, args=()):
                try:
                    row = c.execute(sql, args).fetchone()
                    return row[0] if row else 0
                except Exception:
                    return 0
            out["today_room_msgs"] = int(one(
                "SELECT COUNT(*) FROM room_logs WHERE created_at>=? AND created_at<?", (start, end)) or 0)
            out["today_active_rooms"] = int(one(
                "SELECT COUNT(DISTINCT conv_key) FROM room_logs WHERE created_at>=? AND created_at<?",
                (start, end)) or 0)
            out["today_replies"] = int(one(
                "SELECT COUNT(*) FROM sent_messages WHERE sent_at>=? AND sent_at<?", (start, end)) or 0)
            out["today_tool_calls"] = int(one(
                "SELECT COUNT(*) FROM tool_calls WHERE created_at>=? AND created_at<?", (start, end)) or 0)
            out["today_tool_fails"] = int(one(
                "SELECT COUNT(*) FROM tool_calls WHERE ok=0 AND created_at>=? AND created_at<?",
                (start, end)) or 0)
            try:
                rows = c.execute(
                    "SELECT tool,COUNT(*) n FROM tool_calls WHERE ok=0 AND created_at>=? AND created_at<? "
                    "GROUP BY tool ORDER BY n DESC LIMIT 3", (start, end)).fetchall()
                out["today_fail_tools"] = [{"tool": r[0], "fails": int(r[1])} for r in rows]
            except Exception:
                out["today_fail_tools"] = []
            out["pending_approvals"] = int(one(
                "SELECT COUNT(*) FROM approvals WHERE status='pending'") or 0)
            out["pending_social"] = int(one(
                "SELECT COUNT(*) FROM social_events WHERE status='pending'") or 0)
            out["active_goals"] = int(one(
                "SELECT COUNT(*) FROM goals WHERE status='active'") or 0)
            out["scheduled_msgs"] = int(one(
                "SELECT COUNT(*) FROM reminders WHERE mode='admin_message'") or 0)
            out["saved_image_keywords"] = int(one(
                "SELECT COUNT(DISTINCT keyword) FROM saved_images") or 0)
            out["saved_images"] = int(one("SELECT COUNT(*) FROM saved_images") or 0)
            avg = one("SELECT AVG(duration_ms) FROM traces WHERE created_at>=? AND created_at<?", (start, end))
            out["today_avg_reply_s"] = round(float(avg) / 1000, 1) if avg else None
    except Exception:
        pass
    if out:
        _counts_cache = (now, start, _db_key, dict(out))
    return out


def service_health(ttl: float = 60.0) -> dict:
    global _health_cache
    now = time.time()
    if now - _health_cache[0] < ttl and _health_cache[1]:
        return dict(_health_cache[1])
    units = ["fmbot", "fm-agy-bridge", "fm-bili-bridge",
             "fm-world-bridge", "fm-vless-proxy"]
    services: dict[str, str] = {}
    try:
        res = subprocess.run(["systemctl", "is-active", *units],
                             capture_output=True, text=True, timeout=4)
        states = (res.stdout or "").splitlines()
        for unit, state in zip(units, states):
            services[unit] = state.strip()
    except Exception:
        services = {}
    disk = None
    try:
        usage = shutil.disk_usage("/")
        disk = {"used_pct": round(usage.used * 100 / usage.total),
                "free_gb": round(usage.free / 1e9, 1)}
    except Exception:
        pass
    load = None
    try:
        load = round(os.getloadavg()[0], 2)
    except Exception:
        pass
    health = {"services": services,
              "all_active": (all(v == "active" for v in services.values()) if services else None),
              "disk": disk, "load1": load}
    _health_cache = (now, health)
    return dict(health)


def _admin_sent_recent(chat_id: str, limit: int = 3) -> list[dict]:
    rows = _load_json_cached(ADMIN_SENT_PATH)
    if not isinstance(rows, list) or not chat_id:
        return []
    key = str(chat_id).split(":")[-1]
    out = []
    for row in reversed(rows):
        if not isinstance(row, dict):
            continue
        stored = str(row.get("chat_id") or "")
        if stored != str(chat_id) and stored.split(":")[-1] != key:
            continue
        ts = _parse_ts(row.get("recorded_at"))
        if time.time() - ts > 86400:
            continue
        out.append({"at": _fmt_ts(ts), "text": sanitize(row.get("body_text"), 80),
                    "source": "admin_direct", "sent_by": "owner_admin"})
        if len(out) >= limit:
            break
    return list(reversed(out))


def snapshot(store, *, is_owner: bool, private: bool, chat_id: str = "",
             section: str = "all", state_path: Path | None = None,
             sent_path: Path | None = None) -> dict:
    """Backend status snapshot. Owner+private gets everything; others safe subset."""
    full = bool(is_owner and private)
    start, end = _today_bounds()
    counts = _db_counts(store, start, end)
    state = _load_json_cached(state_path or ADMIN_STATE_PATH)
    state = state if isinstance(state, dict) else {}

    errors = [e for e in (state.get("recent_errors") or []) if isinstance(e, dict)]
    today_errors = [e for e in errors if start <= _parse_ts(e.get("at")) < end]

    safe = {
        "date": datetime.fromtimestamp(start, CST).strftime("%Y-%m-%d"),
        "today_room_msgs": counts.get("today_room_msgs", 0),
        "today_active_rooms": counts.get("today_active_rooms", 0),
        "today_replies": counts.get("today_replies", 0),
        "today_avg_reply_s": counts.get("today_avg_reply_s"),
        "active_goals": counts.get("active_goals", 0),
        "scheduled_msgs": counts.get("scheduled_msgs", 0),
        "saved_image_keywords": counts.get("saved_image_keywords", 0),
        "saved_images": counts.get("saved_images", 0),
        "health_ok": service_health().get("all_active", True),
    }
    if not full:
        return {"ok": True, "scope": "safe", **safe,
                "note": "群聊/非主人仅可见安全子集；待审、审计、额度、运维细节只有主人私聊能查。"}

    audit = [a for a in (state.get("audit") or []) if isinstance(a, dict)]
    pinned = [str(x) for x in (state.get("pinned_chats") or [])]
    muted = [str(x) for x in (state.get("muted_chats") or [])]
    unmuted = [str(x) for x in (state.get("unmuted_chats") or [])]
    hidden = [str(x) for x in (state.get("hidden_chats") or [])]
    cid = str(chat_id or "").split(":")[-1]
    try:
        disabled = sorted((store.tool_disabled() or {}).keys())
    except Exception:
        disabled = []
    out = {
        "ok": True, "scope": "owner", **safe,
        "pending_approvals": counts.get("pending_approvals", 0),
        "pending_social": counts.get("pending_social", 0),
        "today_tool_calls": counts.get("today_tool_calls", 0),
        "today_tool_fails": counts.get("today_tool_fails", 0),
        "today_fail_tools": counts.get("today_fail_tools", []),
        "today_backend_errors": len(today_errors),
        "latest_backend_error": (
            {"at": _fmt_ts(_parse_ts(today_errors[-1].get("at"))),
             "component": sanitize(today_errors[-1].get("component"), 40),
             "error": sanitize(today_errors[-1].get("error"), 140)}
            if today_errors else None),
        "disabled_skills": disabled,
        "ui_state": {
            "pinned_count": len(pinned), "pinned": pinned[:20],
            "muted_explicit_count": len(muted), "unmuted_exceptions": unmuted[:20],
            "hidden_count": len(hidden),
            "muted_default": True,
            "current_chat_pinned": cid in pinned if cid else None,
            "current_chat_muted": (cid not in unmuted) if cid else None,
        },
        "recent_audit": [
            {"at": _fmt_ts(_parse_ts(a.get("at"))), "action": sanitize(a.get("action"), 40),
             "collection": sanitize(a.get("collection"), 40),
             "item_id": sanitize(a.get("item_id"), 40), "actor": sanitize(a.get("actor"), 20)}
            for a in audit[-8:]
        ],
        "health": service_health(),
    }
    # Detail sections fetched on demand (kept out of the per-turn block).
    if section in ("pending", "all"):
        try:
            out["pending_approval_items"] = [
                {"id": a.get("id"), "kind": a.get("kind"), "title": sanitize(a.get("title"), 80),
                 "at": _fmt_ts(a.get("created_at") or 0)}
                for a in store.list_approvals("pending")[:8]]
        except Exception:
            out["pending_approval_items"] = []
        try:
            out["pending_social_items"] = [
                {"id": e.get("id"), "kind": e.get("kind"),
                 "user_name": sanitize(e.get("user_name"), 40),
                 "group_name": sanitize(e.get("group_name"), 60),
                 "at": _fmt_ts(e.get("created_at") or 0)}
                for e in store.list_social_events("pending", limit=8)]
        except Exception:
            out["pending_social_items"] = []
    if section in ("schedules", "all"):
        try:
            out["scheduled_items"] = [
                {"id": s.get("id"), "room": s.get("room"), "text": sanitize(s.get("text"), 80),
                 "due": _fmt_ts(s.get("due_at") or 0), "repeat": s.get("repeat") or "",
                 "failed": bool(s.get("failed"))}
                for s in store.admin_schedules()[:10]]
        except Exception:
            out["scheduled_items"] = []
        try:
            out["goal_items"] = [
                {"id": g.get("id"), "title": sanitize(g.get("title"), 60),
                 "interval_min": g.get("interval_min"),
                 "last_result": sanitize(g.get("last_result"), 100)}
                for g in store.list_goals("active")[:8]]
        except Exception:
            out["goal_items"] = []
    if section in ("daily", "all"):
        try:
            work = store.daily_work(start, end)
            out["daily"] = {"fm_replies_groups": work.get("replies"),
                            "active_groups": work.get("active_groups"),
                            "top_askers": work.get("top_askers", [])[:5]}
        except Exception:
            out["daily"] = {}
    return out


_identity_cache: tuple[float, dict] = (0.0, {})

def _fetch_json(url, headers=None, timeout=3.0):
    with urlopen(Request(url, headers=headers or {}), timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", errors="replace"))

def model_identity(store, cfg, vault, fetch=None) -> dict:
    """Selected vs actually-replying model. Cached 45s per selected model; fetch injectable for tests."""
    global _identity_cache
    sel_provider = str(getattr(cfg,"primary_provider","agy") or "agy")
    sel_model = {"agy": getattr(cfg,"agy_model","") or "gemini-4-hydrogen-medium",
                 "codex": getattr(cfg,"codex_model","") or "gpt-6.2-sol",
                 "deepseek": getattr(cfg,"deepseek_model","") or "deepseek-chat"}.get(sel_provider,"")
    effort = str(getattr(cfg,"reasoning_effort","") or "")
    try:
        from .model_management import selected_model
        prof = selected_model(store,"smart")
        if prof:
            sel_provider=str(prof.get("provider") or sel_provider)
            sel_model=str(prof.get("model") or sel_model)
            effort=str(prof.get("effort") or effort)
    except Exception:
        pass
    now=time.time()
    cached = _identity_cache[1]
    if (
        fetch is None
        and now - _identity_cache[0] < 45
        and cached
        and cached.get("selected_provider") == sel_provider
        and cached.get("selected_model") == sel_model
        and cached.get("effort") == effort
    ):
        return dict(cached)
    fetch = fetch or _fetch_json
    fb={}; quota={}
    try:
        h=fetch(str(getattr(cfg,"agy_url","http://172.20.0.1:18788")).rstrip("/")+"/health")
        if isinstance(h,dict): fb=h.get("fallback") or {}
    except Exception: pass
    if sel_provider=="codex":
        try:
            headers={"Authorization":"Bearer "+vault.codex_api_key} if getattr(vault,"codex_api_key","") else {}
            q=fetch(str(getattr(cfg,"codex_url","http://172.20.0.1:18787")).rstrip("/")+"/v1/codex/quota",headers)
            if isinstance(q,dict): quota=q
        except Exception: pass
    actual_provider, actual_model = sel_provider, sel_model
    relay=False; reason=""; reset=""
    # Codex quota exhausted -> chain falls to DeepSeek.
    fields=quota.get("fields") if isinstance(quota.get("fields"),list) else []
    five=[f for f in fields if isinstance(f,list) and len(f)>=2 and "5" in str(f[0])]
    five_txt=" ".join(str(x) for f in five for x in f)
    if sel_provider=="codex" and (quota.get("available") is False or re.search(r"(?<![\d.])0(?:\.0)?%",five_txt)):
        actual_provider,actual_model,relay="deepseek",(getattr(cfg,"deepseek_model","") or "deepseek-chat"),True
        reason="Codex 5小时额度耗尽"
        m=re.search(r"(\d{2}-\d{2}\s+\d{2}:\d{2})",five_txt)
        reset=m.group(1) if m else ""
    elif sel_provider=="agy" and fb.get("active"):
        target=str(fb.get("target") or fb.get("tier") or "deepseek").lower()
        relay=True; reason="Gemini额度不足/上游不可用，自动接力"
        reset=str(fb.get("reset_hint") or "")
        if "deepseek" in target:
            actual_provider,actual_model="deepseek",(getattr(cfg,"deepseek_model","") or "deepseek-chat")
        elif "codex" in target:
            actual_provider,actual_model="codex",(getattr(cfg,"codex_model","") or "gpt-6.2-sol")
        else:
            actual_provider,actual_model=target,target
    out={"selected_provider":sel_provider,"selected_model":sel_model,"effort":effort,
         "actual_provider":actual_provider,"actual_model":actual_model,
         "relay":relay,"reason":reason,"reset":reset}
    if fetch is _fetch_json or True:
        _identity_cache=(now,out)
    return dict(out)

def identity_block(identity: dict, *, full: bool) -> str:
    if not identity: return ""
    sel=f"{identity.get('selected_model') or identity.get('selected_provider')}"
    if identity.get("effort"): sel+=f" {identity['effort']}"
    act=str(identity.get("actual_model") or identity.get("actual_provider") or "")
    if identity.get("relay"):
        core=f"已选模型{sel}，但当前实际回复由{act}接力"
        if full:
            if identity.get("reason"): core+=f"（{identity['reason']}"
            if identity.get("reset"): core+=f"，预计{identity['reset']}恢复"
            if identity.get("reason"): core+="）"
    else:
        core=f"已选模型{sel}，当前实际回复模型也是{act}，无接力"
    return ("[模型身份（实时，以此为准）]"+core+"。被问你是什么模型/谁在回复时按实际回复模型答，"
            "可顺带说明已选模型与接力状态；不要凭旧印象或表达风格自称Gemini/GPT/DeepSeek，"
            "风格标签不代表底层模型。没被问时不要主动汇报。")


def context_block(store, *, is_owner: bool, private: bool, chat_id: str = "",
                  model_name: str = "", identity: dict | None = None) -> str:
    """Compact per-turn injection (owner-private ~300 chars, group ~120)."""
    try:
        snap = snapshot(store, is_owner=is_owner, private=private, chat_id=chat_id,
                        section="overview")
    except Exception:
        return ""
    sent = []
    try:
        sent = _admin_sent_recent(chat_id)
    except Exception:
        sent = []
    sent_line = ""
    if sent:
        sent_line = ("老大曾从后台以你的身份直发（不是你自己说的，别主动宣扬，被问起再说明）："
                     + "；".join(f"[{s['at']}] {s['text']}" for s in sent))
    if snap.get("scope") != "owner":
        line = (f"[后台状态] 今日群聊{snap['today_room_msgs']}条/{snap['today_active_rooms']}个会话，"
                f"你已回复{snap['today_replies']}条；活跃盯梢{snap['active_goals']}个，"
                f"定时消息{snap['scheduled_msgs']}条；服务{'正常' if snap['health_ok'] else ('未知' if snap['health_ok'] is None else '有异常')}。"
                "被问后台/概览/日报细节时调 admin_status 工具，不要编造。")
        ib = identity_block(identity or {}, full=False)
        return (ib+"\n" if ib else "") + line + ("\n" + sent_line if sent_line else "")
    bits = [f"今日消息{snap['today_room_msgs']}条/{snap['today_active_rooms']}会话，回复{snap['today_replies']}条"]
    pending = snap["pending_approvals"] + snap["pending_social"]
    bits.append(f"待审{pending}（审批{snap['pending_approvals']}/社交{snap['pending_social']}）")
    bits.append(f"今日异常{snap['today_backend_errors']}，技能失败{snap['today_tool_fails']}/{snap['today_tool_calls']}")
    if snap["today_fail_tools"]:
        bits.append("失败最多:" + ",".join(f"{t['tool']}×{t['fails']}" for t in snap["today_fail_tools"]))
    bits.append(f"盯梢{snap['active_goals']}，定时{snap['scheduled_msgs']}")
    if snap["disabled_skills"]:
        bits.append("已禁用技能:" + ",".join(snap["disabled_skills"][:6]))
    ui = snap["ui_state"]
    bits.append(f"置顶{ui['pinned_count']}，免打扰默认全开（例外{len(ui['unmuted_exceptions'])}）")
    health = snap["health"]
    if health.get("all_active") is None:
        bits.append("服务状态未知")
    elif health.get("all_active"):
        bits.append("服务全正常")
    else:
        bits.append("服务有异常:" + ",".join(k for k, v in (health.get("services") or {}).items() if v != "active"))
    if health.get("disk"):
        bits.append(f"磁盘{health['disk']['used_pct']}%")
    if model_name:
        bits.append(f"当前模型{model_name}（额度调 account_balance 查）")
    ib = identity_block(identity or {}, full=True)
    line = ((ib+"\n") if ib else "") + ("[后台状态（FM Control 实时感知）]" + "；".join(bits) + "。"
            "被问后台/待审/审计/运维/日报细节时调 admin_status 工具查证，不要编造；"
            "没被问时不要主动汇报这些数字。")
    return line + ("\n" + sent_line if sent_line else "")


_cap_card_cache: tuple[float, str] = (0.0, "")


def capability_card_block(plugins_dir: str = "/opt/fmbot/plugins", ttl: float = 120.0) -> str:
    """Auto-generated compact capability card from live code/plugins so the LLM stays in sync."""
    global _cap_card_cache
    now = time.time()
    if now - _cap_card_cache[0] < ttl and _cap_card_cache[1]:
        return _cap_card_cache[1]
    from pathlib import Path as _P
    plugins: list[str] = []
    pdir = _P(plugins_dir)
    if pdir.is_dir():
        for mf in sorted(pdir.glob("*/plugin.yaml")):
            try:
                pid = mf.parent.name
                pname = pid
                for raw in mf.read_text(encoding="utf-8", errors="ignore").splitlines():
                    ln = raw.strip()
                    if ln.startswith("name:"):
                        pname = ln.split(":", 1)[1].strip().strip("'\"") or pid
                        break
                plugins.append(pname)
            except Exception:
                continue
    groups: list[str] = []
    try:
        from .typing_quick import _GROUP_NAMES
        groups = [names[0] for names in _GROUP_NAMES.values() if names]
    except Exception:
        pass
    draw_line = ""
    try:
        def _read_sel(fname: str) -> str:
            for d in ("/opt/fm-admin/data", "/opt/fmbot/legacy-runtime"):
                f = _P(d) / fname
                try:
                    if f.is_file():
                        v = f.read_text(encoding="utf-8", errors="ignore").strip()
                        if v:
                            return v
                except Exception:
                    pass
            return ""
        from .tools import load_image_providers
        provs = load_image_providers()
        if provs:
            pri = _read_sel("image-model-selection") or "Gemini"
            fb = _read_sel("image-fallback-selection") or "BCF"
            p_mod = str((provs.get(pri) or {}).get("model") or "").strip()
            f_mod = str((provs.get(fb) or {}).get("model") or "").strip()
            parts_d = []
            if pri in provs or p_mod:
                parts_d.append(f"主力 {pri}（{p_mod}）" if p_mod else f"主力 {pri}")
            if fb and fb != pri and (fb in provs or f_mod):
                parts_d.append(f"备用 {fb}（{f_mod}）" if f_mod else f"备用 {fb}")
            if parts_d:
                draw_line = "- 生图通道：" + "，".join(parts_d) + "\n"
    except Exception:
        draw_line = ""
    plugin_str = "、".join(plugins) if plugins else "无"
    group_str = "、".join(groups) if groups else "仅当前群"
    card = (
        "[FM 实时能力卡（由运行代码自动生成，优先级高于任何旧记忆或群友说法）]\n"
        f"- 已启用插件：{plugin_str}\n"
        f"{draw_line}"
        "- 赛文指令：发「999」或「fm 999」发本群今日 999 赛文（不依赖小二/sw，对话中也可直接调 typing_domain(action='live_contest_text', contest='999')）；发「555」发 AI 赛文，发「fm 555」或「fm cj」查 555 榜；\n"
        f"- 群榜范围：跨群公开群赛文榜仅支持 {group_str}（其他群暂未接入）；所有成绩仅收录至本地数据库出图，不上传外部官网；\n"
        "- 核心能力：chat_log(since_sender='me' 或 hours) 拉大跨度群聊、inspect_chat_image(log_id) 回看历史归档图、web_search/web_browse 联网检索、code_exec 改代码跑单测（主人权限）、workspace_read('daily_audit_latest.md') 查看最新自查简报。"
    )
    _cap_card_cache = (now, card)
    return card
