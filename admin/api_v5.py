"""Unified-fix extensions: sync status, social proxy helpers, masking, entity decode."""
from __future__ import annotations

import html
import re
import time
from urllib.parse import urlparse


def decode_entities(value):
    """Decode HTML entities in plain text (frontend renders as text, no XSS)."""
    if isinstance(value, str):
        # repeat once for double-encoded &amp;amp;
        out = html.unescape(value)
        if "&amp;" in out or "&#" in out:
            out = html.unescape(out)
        return out
    return value


def decode_message_rows(data):
    if not isinstance(data, dict):
        return data
    for key in ("rows", "items", "messages"):
        rows = data.get(key)
        if isinstance(rows, list):
            for r in rows:
                if isinstance(r, dict):
                    for f in ("body_text", "content", "text", "sender_username", "sender_name", "peer_name", "name", "preview"):
                        if isinstance(r.get(f), str):
                            r[f] = decode_entities(r[f])
                    # sender fallback: card -> nickname -> username -> id
                    if not str(r.get("sender_username") or "").strip():
                        r["sender_username"] = str(
                            r.get("sender_card") or r.get("card") or r.get("sender_nickname")
                            or r.get("nickname") or r.get("sender_name") or r.get("sender_id") or ""
                        )
    return data


_SECRET_QS = re.compile(r"(?i)(token|key|secret|password|passwd|auth|sign|signature)=[^&\s]+")


def mask_url(url: object) -> str:
    s = str(url or "").strip()
    if not s:
        return ""
    try:
        u = urlparse(s)
        host = u.hostname or ""
        path = u.path or ""
        if len(path) > 24:
            path = path[:12] + "…" + path[-6:]
        return f"{u.scheme}://{host}{path}" + ("?***" if u.query else "")
    except Exception:
        return _SECRET_QS.sub(r"\1=***", s)[:80]


def mask_subscription(data, is_admin: bool):
    """Readonly sessions never see subscription plaintext."""
    if is_admin or not isinstance(data, dict):
        return data
    out = dict(data)
    for k in list(out.keys()):
        lk = k.lower()
        if any(h in lk for h in ("url", "subscription", "token", "secret", "link")):
            v = out[k]
            out[k] = mask_url(v) if isinstance(v, str) and "://" in v else ("***masked***" if v else v)
    out["masked"] = True
    out["note"] = "只读会话已脱敏，管理员登录后可见完整订阅地址"
    return out


def sanitize_audit_item(item_id: object) -> str:
    s = str(item_id or "")
    if "://" in s:
        return mask_url(s)
    return _SECRET_QS.sub(r"\1=***", s)[:200]


def sync_status(fmbot_req, domain_fetch, onebot_groups_ts: float = 0.0, onebot_friends_ts: float = 0.0) -> dict:
    now = time.time()
    health = {}
    try:
        health = fmbot_req("GET", "/health", None, 4.0) or {}
    except Exception as exc:
        health = {"ok": False, "error": str(exc)}
    sync = {}
    try:
        sync = fmbot_req("GET", "/v1/sync/status", None, 4.0) or {}
    except Exception:
        sync = {}
    domain_ok = None
    domain_err = ""
    try:
        d = domain_fetch("/health") if domain_fetch else {}
        domain_ok = bool(d.get("ok")) if isinstance(d, dict) else None
        if isinstance(d, dict) and not d.get("ok"):
            domain_err = str(d.get("error") or "")[:200]
    except Exception as exc:
        domain_ok = False
        domain_err = str(exc)[:200]
    alerts = []
    if not health.get("ok"):
        alerts.append({"level": "error", "service": "fmbot", "message": "FM 核心无响应", "detail": str(health.get("error") or "")[:200]})
    elif health.get("onebot_enabled") is False:
        alerts.append({"level": "warn", "service": "onebot", "message": "QQ 通道未启用"})
    if domain_ok is False:
        alerts.append({"level": "error", "service": "domain", "message": "文库/赛文服务无响应", "detail": domain_err})
    last = sync.get("last_reconcile") or {}
    if isinstance(last, dict) and last.get("errors"):
        alerts.append({"level": "warn", "service": "sync", "message": "上次群/好友对账有错误", "detail": "; ".join(str(x)[:120] for x in last["errors"][:3])})
    return {
        "ok": not any(a["level"] == "error" for a in alerts),
        "at": now,
        "fmbot": {"ok": bool(health.get("ok")), "onebot_enabled": health.get("onebot_enabled"),
                  "matrix_enabled": health.get("matrix_enabled"),
                  "social_pending": health.get("social_pending", sync.get("social_pending", 0)),
                  "pending_approvals": health.get("pending_approvals", sync.get("pending_approvals", 0)),
                  "disabled_tools": health.get("disabled_tools") or []},
        "domain": {"ok": domain_ok, "error": domain_err},
        "onebot_cache": {"groups_at": onebot_groups_ts or None, "friends_at": onebot_friends_ts or None},
        "last_reconcile": last,
        "alerts": alerts,
        "badges": badge_counts(
            alerts,
            health.get("social_pending", sync.get("social_pending", 0)),
            health.get("pending_approvals", sync.get("pending_approvals", 0)),
        ),
    }


# ── 全局壳扩展：角标计数 / 操作留痕与撤销 / ⌘K 搜索合并 ─────────────────────
# 挂载说明：api_v5 是被 app.py 导入的辅助模块，没有自己的路由表。
# sync_status() 已被 GET /api/v2/sync/status 调用，下方 badges 字段随之生效；
# 其余函数需 app.py 在 _handle_api_v2 中加一行分发后才成为接口，例如：
#   elif route.startswith("shell/"):
#       data = v5.handle_shell_route(route, self.command, query, payload_or_none,
#                                    {"audit_items": lambda: filtered_audit(query)})
# 在此之前前端直接使用既有真实接口（/api/logs、/api/v2/chats|members|messages），
# 撤销计划逻辑与前端 app.tsx 的 undoPlan 保持一致。

def _as_int(value) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def badge_counts(alerts, social_pending, pending_approvals, online: bool = True) -> dict:
    """导航/顶栏红点角标的真实计数：异常 = sync alerts（+断线），待审批 = 社交待审+审批待办。"""
    alerts = alerts if isinstance(alerts, list) else []
    channel = sum(1 for a in alerts if isinstance(a, dict) and a.get("service") == "onebot")
    alert_total = len(alerts) + (0 if online else 1)
    pending = _as_int(social_pending) + _as_int(pending_approvals)
    return {
        "alerts": alert_total,
        "channel_alerts": channel,
        "sys_alerts": alert_total - channel,
        "social_pending": _as_int(social_pending),
        "pending_approvals": _as_int(pending_approvals),
        "pending": pending,
        "total": alert_total + pending,
    }


AUDIT_LABELS = {
    "send:qq_group": "群聊发消息", "send:qq_private": "私聊发消息",
    "delete:chats": "隐藏会话", "restore:chats": "恢复隐藏会话",
    "hide:group": "隐藏群", "leave:group": "退出群/删好友", "remove:group": "移出群记录",
    "restore:groups": "恢复隐藏群", "rename:group": "群改名",
    "approval:fmbot": "审批决定", "social_decide:social": "社交事件决定",
    "social_simulate:social": "社交事件模拟", "humanlike:fmbot": "拟人开关",
    "set:triggers": "触发规则", "set:persona": "人设修改", "cancel:scheduled": "取消定时",
    "switch:model": "切换模型", "set:capability": "群能力开关", "save:config.toml": "保存配置",
    "save:memory": "保存记忆", "delete:memory": "删除记忆", "create:tokens": "创建令牌",
    "revoke:tokens": "撤销令牌", "change_password:auth": "修改密码", "deploy:ops": "运维部署",
    "rollback:ops": "运维回滚", "backup:config.toml": "配置备份", "goal_add:fmbot": "新增目标",
    "goal_complete:fmbot": "完成目标", "heartbeat:fmbot": "手动心跳", "ask:fmbot": "向 FM 提问",
    "reconcile:sync": "群/好友对账", "digest:reports": "生成日报", "export:chat": "导出聊天",
    "export:audit": "导出留痕", "kick:sessions": "踢出会话", "restart:qq": "重启 QQ",
    "refresh:qq.screen": "刷新 QQ 画面",
}


def audit_label(item) -> str:
    if not isinstance(item, dict):
        return "后台操作"
    return AUDIT_LABELS.get(
        f"{item.get('action')}:{item.get('collection')}",
        f"{item.get('collection') or '后台'} · {item.get('action') or '操作'}",
    )


def record_audit_entry(action, collection, item_id, actor="admin", result="已执行", detail="") -> dict:
    """生成一条带结果的留痕记录（供 app.py record_audit 升级时使用，含失败留痕）。"""
    return {
        "action": str(action or "")[:60],
        "collection": str(collection or "")[:60],
        "item_id": sanitize_audit_item(item_id),
        "actor": str(actor or "admin")[:80] or "admin",
        "result": str(result or "已执行")[:40],
        "detail": sanitize_audit_item(detail) if detail else "",
        "at": time.time(),
    }


def undo_plan(item, history=None) -> dict:
    """给出一条留痕的撤销计划：能撤销的给出既有接口的 method/path/body，不能的明示原因。"""
    if not isinstance(item, dict):
        return {"undoable": False, "reason": "留痕格式异常"}
    action = str(item.get("action") or "")
    collection = str(item.get("collection") or "")
    item_id = str(item.get("item_id") or "")
    if (action == "hide" and collection == "group") or (action == "delete" and collection == "chats"):
        return {"undoable": True, "label": "恢复隐藏", "method": "POST",
                "path": "/api/v2/group/leave", "body": {"mode": "restore_all"},
                "warn": "后端只支持一次性恢复全部隐藏的群与会话，无法只恢复这一个。"}
    if action == "humanlike" and collection == "fmbot":
        m = re.match(r"^(.*):(true|false)$", item_id, re.I)
        if m:
            enabled = m.group(2).lower() != "true"
            return {"undoable": True, "label": "重新开启拟人" if enabled else "重新关闭拟人",
                    "method": "POST", "path": "/api/v2/fmbot/humanlike",
                    "body": {"scope": m.group(1), "chat_id": m.group(1), "enabled": enabled}}
        return {"undoable": False, "reason": "留痕未记录开关范围，无法自动撤销"}
    if action == "switch" and collection == "model":
        history = history if isinstance(history, list) else []
        try:
            idx = history.index(item)
        except ValueError:
            idx = -1
        prev = next((x for x in history[idx + 1:]
                     if isinstance(x, dict) and x.get("action") == "switch"
                     and x.get("collection") == "model" and str(x.get("item_id") or "") != item_id), None)
        if prev:
            provider, _, effort = str(prev.get("item_id") or "").partition(":")
            return {"undoable": True, "label": f"切回 {prev.get('item_id')}", "method": "POST",
                    "path": "/api/v2/models/switch", "body": {"provider": provider, "effort": effort},
                    "warn": f"将模型切回上一次的 {prev.get('item_id')}？"}
        return {"undoable": False, "reason": "留痕中没有上一个模型，无法切回"}
    if action == "create" and collection == "tokens" and item_id:
        return {"undoable": True, "label": "撤销该令牌", "method": "DELETE",
                "path": "/api/auth/tokens/" + item_id, "body": None,
                "warn": "撤销后该访问令牌立即失效。"}
    reasons = {
        "send": "消息已发出，无法撤回", "leave": "已退群/删好友，无法自动恢复",
        "remove": "记录已移出，无法自动恢复", "approval": "审批决定已生效，不可撤销",
        "social_decide": "决定已生效，不可撤销", "cancel": "定时已取消，原任务无法恢复",
        "save": "留痕未记录修改前内容，无法自动回滚", "delete": "删除内容未留档，无法恢复",
        "rename": "留痕未记录原名称", "set": "留痕未记录修改前的值",
        "deploy": "部署不可在此撤销", "rollback": "回滚不可在此撤销", "restart": "重启已执行",
        "revoke": "令牌已撤销，无法恢复", "change_password": "密码修改不可撤销",
        "kick": "会话已踢出", "goal_complete": "目标完成不可撤销",
    }
    return {"undoable": False, "reason": reasons.get(action, "该操作不可撤销")}


def audit_view(items) -> dict:
    """留痕列表视图：补中文标签、结果与撤销计划（items 保持传入的倒序）。"""
    items = [x for x in (items or []) if isinstance(x, dict)]
    out = []
    for item in items:
        row = dict(item)
        row["label"] = audit_label(item)
        row.setdefault("result", "已执行")
        row["undo"] = undo_plan(item, items)
        out.append(row)
    return {"items": out, "total": len(out)}


def search_merge(chats, members, messages, query: str, limit: int = 8) -> dict:
    """⌘K 搜索结果归一化（群/人/消息），供服务端聚合搜索挂载后使用。"""
    q = str(query or "").strip().lower()
    chats = [c for c in (chats or []) if isinstance(c, dict)]
    if q:
        chats = [c for c in chats
                 if q in f"{c.get('name') or ''} {c.get('chat_id')} {c.get('preview') or ''}".lower()]
    return {
        "chats": chats[:limit],
        "members": [m for m in (members or []) if isinstance(m, dict)][:limit],
        "messages": [m for m in (messages or []) if isinstance(m, dict)][:limit],
    }


def handle_shell_route(route, method, query, payload, deps) -> dict:
    """全局壳路由分发（待 app.py 挂载）：shell/audit、shell/audit/undo-plan、shell/badges。"""
    route = str(route or "").strip("/")
    method = str(method or "GET").upper()
    deps = deps if isinstance(deps, dict) else {}
    if route == "shell/audit" and method == "GET":
        fn = deps.get("audit_items")
        return audit_view(fn() if callable(fn) else [])
    if route == "shell/audit/undo-plan" and method == "POST":
        payload = payload if isinstance(payload, dict) else {}
        return {"undo": undo_plan(payload.get("item") or {}, payload.get("history") or [])}
    if route == "shell/badges" and method == "GET":
        fn = deps.get("sync_status")
        status = fn() if callable(fn) else {}
        return {"badges": (status or {}).get("badges") or badge_counts([], 0, 0)}
    raise ValueError(f"未知 shell 路由：{route}")
