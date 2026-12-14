"""FM 行为后台管理：每群风格/触发词、敏感词/黑名单、定时消息、存图图库。

数据全部落在 fmbot 现有存储里，改后不重启即生效：
- 触发词：kv_state ``trigger_words:qq_group_<gid>``（onebot/matrix 每条消息现读）
- 回复风格：memory ``qq/group_persona/<gid>.md``（build_persona_context 每轮现读；
  空文件 = 回退默认群人设，与 chat_persona 工具 clear 语义一致）
- 敏感词/黑名单：kv_state ``behavior_sensitive_words`` / ``behavior_blocked_users``
  （onebot/matrix 入口现读，命中静默忽略，与 guarded_bot 一致；主人豁免）
- 定时消息：reminders 表 mode='admin_message'（ChatBackground.deliver_due 原样发送，
  repeat='daily' 发送后自动顺延一天）
- 存图图库：saved_images 表（删图只删索引行，归档媒体文件保留，可恢复）
"""
from __future__ import annotations

import json
import re
import time
from pathlib import Path

from .auto_collect import (AUTO_COLLECT_DAILY_LIMIT, AUTO_COLLECT_HOURLY_LIMIT,
                           AUTO_COLLECT_KEYWORD, auto_collect_global_enabled,
                           auto_collect_group_enabled)
from .scoped_memory import legacy_bridge_qq_id, read_memory, write_memory

SENSITIVE_KEY = "behavior_sensitive_words"
BLOCKED_KEY = "behavior_blocked_users"
STYLE_LIMIT = 1200
SENSITIVE_LIMIT = 500
BLOCKED_LIMIT = 500


class BehaviorError(ValueError):
    pass


# ── 敏感词 / 黑名单（入口现读）────────────────────────────────────────
def _load_list(store, key: str) -> list:
    try:
        data = json.loads(store.get_kv(key, "[]") or "[]")
    except ValueError:
        return []
    return data if isinstance(data, list) else []


def sensitive_words(store) -> list[str]:
    return [str(w) for w in _load_list(store, SENSITIVE_KEY) if str(w).strip()]


def blocked_users(store) -> list[dict]:
    out = []
    for item in _load_list(store, BLOCKED_KEY):
        if isinstance(item, dict) and str(item.get("user_id") or "").strip():
            out.append({"user_id": str(item["user_id"]).strip(),
                        "note": str(item.get("note") or "")[:80],
                        "added_at": float(item.get("added_at") or 0)})
        elif isinstance(item, str) and item.strip():
            out.append({"user_id": item.strip(), "note": "", "added_at": 0.0})
    return out


def _squash(text: str) -> str:
    return re.sub(r"\s+", "", (text or "").casefold())


def behavior_block_reason(store, sender: str, text: str, *, is_owner: bool = False,
                          matrix: bool = False) -> str:
    """命中返回 'blocked_user' / 'sensitive_word'，否则 ''。主人豁免，防把自己锁死。"""
    if is_owner:
        return ""
    uid = legacy_bridge_qq_id(sender) if matrix else str(sender or "")
    uid = uid or str(sender or "")
    if uid and uid in {u["user_id"] for u in blocked_users(store)}:
        return "blocked_user"
    words = sensitive_words(store)
    if words and text:
        hay = _squash(text)
        for word in words:
            needle = _squash(word)
            if needle and needle in hay:
                return "sensitive_word"
    return ""


def _clean_word(word: object, *, what: str = "敏感词") -> str:
    w = str(word or "").strip()
    if not (1 <= len(w) <= 64) or any(ch in w for ch in "\r\n"):
        raise BehaviorError(f"{what}须为 1–64 字的单行文本。")
    return w


def set_sensitive(store, body: dict) -> dict:
    action = str(body.get("action") or "add")
    current = {w.casefold(): w for w in sensitive_words(store)}
    if action == "set":
        words = body.get("words")
        if not isinstance(words, list):
            raise BehaviorError("words 必须是字符串数组。")
        current = {}
        for w in words:
            cw = _clean_word(w)
            current[cw.casefold()] = cw
    elif action in ("add", "remove"):
        cw = _clean_word(body.get("word"))
        if action == "add":
            current[cw.casefold()] = cw
        else:
            current.pop(cw.casefold(), None)
    else:
        raise BehaviorError("未知敏感词操作。")
    if len(current) > SENSITIVE_LIMIT:
        raise BehaviorError(f"敏感词最多 {SENSITIVE_LIMIT} 个。")
    result = sorted(current.values())
    store.set_kv(SENSITIVE_KEY, json.dumps(result, ensure_ascii=False))
    return {"ok": True, "sensitive_words": result}


def set_blocked(store, cfg, body: dict) -> dict:
    action = str(body.get("action") or "add")
    uid = str(body.get("user_id") or "").strip()
    if not uid or len(uid) > 64 or any(ch in uid for ch in "\r\n \t"):
        raise BehaviorError("user_id 须为 QQ 号或 Matrix ID（无空格）。")
    if action == "add" and uid in {str(x) for x in (cfg.owner_ids or [])}:
        raise BehaviorError("不能把主人加入黑名单。")
    users = {u["user_id"]: u for u in blocked_users(store)}
    if action == "add":
        users[uid] = {"user_id": uid, "note": str(body.get("note") or "")[:80],
                      "added_at": time.time()}
    elif action == "remove":
        users.pop(uid, None)
    else:
        raise BehaviorError("未知黑名单操作。")
    if len(users) > BLOCKED_LIMIT:
        raise BehaviorError(f"黑名单最多 {BLOCKED_LIMIT} 人。")
    result = sorted(users.values(), key=lambda u: u["user_id"])
    store.set_kv(BLOCKED_KEY, json.dumps(result, ensure_ascii=False))
    return {"ok": True, "blocked_users": result}


# ── 每群风格 / 触发词 ────────────────────────────────────────────────
def _group_id(body_or_value) -> str:
    gid = str((body_or_value or {}).get("group_id") if isinstance(body_or_value, dict)
              else body_or_value or "").strip()
    if not re.fullmatch(r"[0-9]{5,20}", gid):
        raise BehaviorError("group_id 必须是数字群号。")
    return gid


def _style_path(gid: str) -> Path:
    return Path("qq", "group_persona", f"{gid}.md")


def group_config(store, cfg, gid: str) -> dict:
    style = read_memory(cfg.memory_dir, [_style_path(gid)], STYLE_LIMIT)
    default_style = read_memory(
        cfg.memory_dir, [Path("qq", "group_persona", "_default.md")], STYLE_LIMIT)
    return {
        "group_id": gid,
        "active": gid in {str(x) for x in (cfg.active_groups or [])},
        "triggers": store.chat_triggers(f"qq_group_{gid}"),
        "style": style,
        "has_own_style": bool(style),
        "default_style": default_style,
        "saved_image_enabled": store.get_kv(f"saved_image:qq_group_{gid}", "1") != "0",
        "auto_collect_enabled": auto_collect_group_enabled(store, f"qq_group_{gid}"),
    }


def set_group(store, cfg, body: dict) -> dict:
    gid = _group_id(body)
    if "triggers" in body and body["triggers"] is not None:
        words = body["triggers"]
        if not isinstance(words, list) or not all(
                isinstance(w, str) and 2 <= len(w.strip()) <= 32
                and not any(ch in w for ch in "\r\n") and w.strip()[0] not in "/!"
                for w in words):
            raise BehaviorError("触发词须为 2–32 字的普通文本（不能以 / 或 ! 开头）。")
        try:
            store.chat_triggers(f"qq_group_{gid}", "set", [w.strip() for w in words])
        except ValueError as exc:
            raise BehaviorError(str(exc)) from exc
    if body.get("clear_style"):
        write_memory(cfg.memory_dir, _style_path(gid), "")
    elif "style" in body and body["style"] is not None:
        style = str(body["style"]).strip()
        if not style:
            raise BehaviorError("回复风格不能为空（恢复默认请用 clear_style）。")
        if len(style) > STYLE_LIMIT:
            raise BehaviorError(f"回复风格超过 {STYLE_LIMIT} 字上限（当前 {len(style)} 字）。")
        write_memory(cfg.memory_dir, _style_path(gid), style)
    if "saved_image_enabled" in body and body["saved_image_enabled"] is not None:
        store.set_kv(f"saved_image:qq_group_{gid}",
                     "1" if body["saved_image_enabled"] else "0")
    if "auto_collect_enabled" in body and body["auto_collect_enabled"] is not None:
        store.set_kv(f"auto_collect:qq_group_{gid}",
                     "1" if body["auto_collect_enabled"] else "0")
    if "active" in body and body["active"] is not None:
        # 发言白名单：cfg.active_groups 现读现生效 + runtime overrides 持久化 + 注册表同步
        if not isinstance(body["active"], bool):
            raise BehaviorError("active 必须是布尔值 true/false。")
        groups = [str(x) for x in (cfg.active_groups or [])]
        if body["active"] and gid not in groups:
            groups.append(gid)
        if not body["active"]:
            groups = [x for x in groups if x != gid]
        cfg.active_groups = groups
        from .config import save_runtime_overrides
        save_runtime_overrides({"active_groups": list(groups)})
        try:
            reg = json.loads(store.get_kv(f"group_registry:{gid}") or "{}")
        except ValueError:
            reg = {}
        reg.update({"group_id": gid, "active": bool(body["active"]),
                    "updated_at": time.time()})
        store.set_kv(f"group_registry:{gid}", json.dumps(reg, ensure_ascii=False))
    return {"ok": True, "group": group_config(store, cfg, gid),
            "note": "已保存，下一条消息即生效，无需重启。"}


# ── 定时消息 ─────────────────────────────────────────────────────────
def set_schedule(store, cfg, body: dict) -> dict:
    action = str(body.get("action") or "create")
    if action == "delete":
        sid = body.get("id")
        if type(sid) is not int or sid <= 0:
            raise BehaviorError("id 必须是正整数。")
        if not store.admin_schedule_delete(sid):
            raise BehaviorError("定时消息不存在或正在发送中。")
        return {"ok": True, "deleted": sid, "schedules": store.admin_schedules()}
    if action != "create":
        raise BehaviorError("未知定时消息操作。")
    gid = _group_id(body)
    text = str(body.get("text") or "").strip()
    if not text or len(text) > 2000:
        raise BehaviorError("定时消息正文须为 1–2000 字。")
    repeat = str(body.get("repeat") or "")
    if repeat not in ("", "daily"):
        raise BehaviorError("repeat 只支持空（一次）或 daily（每天）。")
    now = time.time()
    due = body.get("due_at")
    if due is None and body.get("delay_seconds") is not None:
        delay = body["delay_seconds"]
        if type(delay) not in (int, float) or not (1 <= delay <= 366 * 86400):
            raise BehaviorError("delay_seconds 须在 1 秒到 366 天之间。")
        due = now + float(delay)
    if type(due) not in (int, float) or not (now - 60 <= float(due) <= now + 366 * 86400):
        raise BehaviorError("due_at 必须是未来一年内的 Unix 时间戳（秒）。")
    row = store.admin_schedule_create(f"qq_group_{gid}", text, float(due), repeat)
    return {"ok": True, "schedule": row, "schedules": store.admin_schedules(),
            "note": "到点由 FM 原样发送到该群；群未启用/离线时顺延重试。"}


# ── 存图图库 ─────────────────────────────────────────────────────────
def _clean_keyword(keyword: object) -> str:
    kw = str(keyword or "").strip()
    if not (1 <= len(kw) <= 30) or any(ch in kw for ch in " \t\r\n") or ".jpg" in kw.casefold():
        raise BehaviorError("关键词须为 1–30 字、无空格、不能带 .jpg。")
    return kw


def auto_collect_overview(store, groups: list[dict]) -> dict:
    return {
        "global_enabled": auto_collect_global_enabled(store),
        "keyword": AUTO_COLLECT_KEYWORD,
        "daily_limit_per_group": AUTO_COLLECT_DAILY_LIMIT,
        "hourly_limit_per_group": AUTO_COLLECT_HOURLY_LIMIT,
        "per_group": {g["group_id"]: auto_collect_group_enabled(
            store, f"qq_group_{g['group_id']}") for g in groups},
        "stats": store.auto_collect_stats(),
    }


def set_saved_images(store, body: dict) -> dict:
    action = str(body.get("action") or "")
    if action == "auto_collect":
        # 后台开关：不带 group_id 改全局，带 group_id 改该群（与群内命令同状态）。
        enabled = body.get("enabled")
        if not isinstance(enabled, bool):
            raise BehaviorError("enabled 必须是布尔值 true/false。")
        if body.get("group_id"):
            gid = _group_id(body)
            store.set_kv(f"auto_collect:qq_group_{gid}", "1" if enabled else "0")
            return {"ok": True, "group_id": gid, "auto_collect_enabled": enabled,
                    "saved_images": store.saved_images_admin()}
        store.set_kv("auto_collect:global", "1" if enabled else "0")
        return {"ok": True, "auto_collect_global_enabled": enabled,
                "saved_images": store.saved_images_admin()}
    if action in ("delete", "delete_keyword") and body.get("confirm") is not True:
        raise BehaviorError("删除需带 confirm=true（前端二次确认后才传）。")
    if action == "delete":
        sid = body.get("id")
        if type(sid) is not int or sid <= 0:
            raise BehaviorError("id 必须是正整数。")
        removed = store.saved_image_delete(sid)
        if not removed:
            raise BehaviorError("图片不存在（可能已删）。")
        return {"ok": True, "deleted": removed, "saved_images": store.saved_images_admin()}
    if action == "delete_keyword":
        kw = _clean_keyword(body.get("keyword"))
        removed = store.saved_images_delete_keyword(kw)
        if not removed:
            raise BehaviorError("该关键词下没有图片。")
        return {"ok": True, "deleted_count": removed,
                "saved_images": store.saved_images_admin()}
    if action == "rename_keyword":
        kw = _clean_keyword(body.get("keyword"))
        new_kw = _clean_keyword(body.get("new_keyword"))
        if kw == new_kw:
            raise BehaviorError("新旧关键词相同。")
        moved, merged = store.saved_images_rename_keyword(kw, new_kw)
        if not moved and not merged:
            raise BehaviorError("该关键词下没有图片。")
        return {"ok": True, "moved": moved, "merged_duplicates": merged,
                "saved_images": store.saved_images_admin()}
    raise BehaviorError("未知图库操作。")


# ── 总览 / 分派 ──────────────────────────────────────────────────────
def overview(store, cfg, group_id: str = "") -> dict:
    names: dict[str, str] = {}
    for key, value in store.kv_prefix("group_registry:").items():
        try:
            data = json.loads(value["value"] or "{}")
        except ValueError:
            continue
        gid = key.split(":", 1)[1]
        if gid.isdigit():
            names[gid] = str(data.get("name") or "")
    groups = [{"group_id": gid, "name": names.get(gid, ""),
               "active": gid in {str(x) for x in (cfg.active_groups or [])}}
              for gid in sorted(set(names) | {str(x) for x in (cfg.active_groups or [])})]
    selected = group_id.strip() if group_id else (groups[0]["group_id"] if groups else "")
    saved_image = {}
    for g in groups:
        gid = g["group_id"]
        saved_image[gid] = store.get_kv(f"saved_image:qq_group_{gid}", "1") != "0"
    return {
        "ok": True,
        "groups": groups,
        "saved_image": saved_image,
        "group": group_config(store, cfg, _group_id(selected)) if selected else None,
        "sensitive_words": sensitive_words(store),
        "blocked_users": blocked_users(store),
        "schedules": store.admin_schedules(),
        "saved_images": store.saved_images_admin(),
        "auto_collect": auto_collect_overview(store, groups),
    }


def handle(store, cfg, route: str, body: dict | None, query: dict) -> dict:
    """route 为 /v1/behavior 之后的部分。抛 BehaviorError 表示参数错误。"""
    body = body or {}
    if route in ("", "overview"):
        return overview(store, cfg, str((query.get("group_id") or [""])[0]))
    if route == "group":
        return set_group(store, cfg, body)
    if route == "sensitive":
        return set_sensitive(store, body)
    if route == "blacklist":
        return set_blocked(store, cfg, body)
    if route == "schedule":
        return set_schedule(store, cfg, body)
    if route == "saved-images":
        return set_saved_images(store, body)
    raise BehaviorError(f"未知 behavior 接口：{route}")
