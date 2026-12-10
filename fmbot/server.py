"""HTTP Control Plane for FMBot (:18800)."""
from __future__ import annotations

import json
import threading
from http import HTTPStatus
from urllib.parse import parse_qs, urlparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .autonomy import AutonomyEngine
from .config import BotConfig, CredentialVault, save_runtime_overrides
from .react import ReactEngine
from .admin_queries import AdminQueryService
from .store import StateStore
from .tools import ToolRegistry


def create_http_server(
    cfg: BotConfig,
    vault: CredentialVault,
    store: StateStore,
    tools: ToolRegistry,
    react: ReactEngine,
    autonomy: AutonomyEngine,
) -> ThreadingHTTPServer:
    admin_q = AdminQueryService(store)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, _fmt: str, *_args: object) -> None:
            return

        def _send_json(self, code: int, obj: dict) -> None:
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _read_json(self) -> dict:
            n = min(int(self.headers.get("Content-Length") or "0"), 1024 * 1024)
            return json.loads(self.rfile.read(n) or b"{}") if n > 0 else {}

        def do_GET(self) -> None:
            if self.path.startswith("/health"):
                self._send_json(HTTPStatus.OK, {
                    "ok": True,
                    "service": "fmbot",
                    "primary_provider": cfg.primary_provider,
                    "agy_model": getattr(cfg, "agy_model", ""),
                    "codex_model": getattr(cfg, "codex_model", "gpt-6.2-sol"),
                    "deepseek_model": getattr(cfg, "deepseek_model", "deepseek-chat"),
                    "reasoning_effort": getattr(cfg, "reasoning_effort", ""),
                    "onebot_enabled": cfg.onebot_enabled,
                    "active_groups": cfg.active_groups,
                    "custom_skills": len(tools.forge.list_skills()),
                    "active_goals": len(store.list_goals("active")),
                    "pending_approvals": len(store.list_approvals("pending")),
                    "humanlike_scopes": tools.humanlike.all_scopes(),
                    "matrix_enabled": cfg.matrix_enabled,
                    "matrix_active_rooms": cfg.matrix_active_rooms,
                    "matrix_qq_bridges": cfg.matrix_qq_bridges,
                })
                return
            if self.path.startswith("/v1/reflections"):
                self._send_json(HTTPStatus.OK, {"ok": True, "reflections": tools.forge.recent_reflections(20)})
                return
            if self.path.startswith("/v1/skills"):
                self._send_json(HTTPStatus.OK, {"ok": True, "skills": tools.forge.list_skills(), "builtin_skills": tools.builtin_skills()})
                return
            if self.path.startswith("/v1/goals/complete"):
                gid = str(body.get("id") or "").strip()
                ok = store.update_goal(gid, status="completed", touched=True) if gid else False
                self._send_json(HTTPStatus.OK if ok else HTTPStatus.NOT_FOUND, {"ok": bool(ok), "id": gid})
                return
            if self.path.startswith("/v1/goals"):
                self._send_json(HTTPStatus.OK, {"ok": True, "goals": store.list_goals()})
                return
            if self.path.startswith("/v1/approvals"):
                self._send_json(HTTPStatus.OK, {"ok": True, "approvals": store.list_approvals()})
                return
            if self.path.startswith("/v1/traces"):
                self._send_json(HTTPStatus.OK, {"ok": True, "traces": store.list_traces(25)})
                return
            if self.path.startswith("/v1/humanlike"):
                self._send_json(HTTPStatus.OK, {"ok": True, "scopes": tools.humanlike.all_scopes(force=True)})
                return
            if self.path.startswith("/v1/config"):
                self._send_json(HTTPStatus.OK, {
                    "ok": True,
                    "host": cfg.host,
                    "port": cfg.port,
                    "primary_provider": cfg.primary_provider,
                    "agy_model": getattr(cfg, "agy_model", ""),
                    "codex_model": getattr(cfg, "codex_model", "gpt-6.2-sol"),
                    "deepseek_model": getattr(cfg, "deepseek_model", "deepseek-chat"),
                    "reasoning_effort": getattr(cfg, "reasoning_effort", ""),
                    "onebot_enabled": cfg.onebot_enabled,
                    "active_groups": cfg.active_groups,
                    "active_users": cfg.active_users,
                    "matrix_enabled": cfg.matrix_enabled,
                    "matrix_active_rooms": cfg.matrix_active_rooms,
                    "autonomy_enabled": cfg.autonomy_enabled,
                    "autonomy_interval_sec": cfg.autonomy_interval_sec,
                    "require_approval_for_forge": cfg.require_approval_for_forge,
                    "secrets_redacted": True,
                })
                return

            parsed = urlparse(self.path)
            p = parsed.path
            qs = parse_qs(parsed.query)
            def qstr(k: str, d: str = "") -> str:
                v = qs.get(k)
                return str(v[0]) if v else d
            def qint(k: str, d: int = 0) -> int:
                try:
                    return int(qstr(k, str(d)))
                except Exception:
                    return d

            if p == "/v1/admin/overview":
                self._send_json(HTTPStatus.OK, admin_q.overview_stats())
                return
            if p == "/v1/admin/messages":
                self._send_json(HTTPStatus.OK, admin_q.query_messages(
                    q=qstr("q"),
                    chat=qstr("chat"),
                    days=qint("days", 0),
                    limit=qint("limit", 100),
                    offset=qint("offset", 0),
                    bot_only=qstr("bot").lower() in ("1", "true", "yes"),
                ))
                return
            if p == "/v1/admin/analytics/messages":
                self._send_json(HTTPStatus.OK, admin_q.analytics_messages(days=qint("days", 14), chat=qstr("chat")))
                return
            if p == "/v1/admin/analytics/latency":
                self._send_json(HTTPStatus.OK, admin_q.analytics_latency(days=qint("days", 7)))
                return
            if p == "/v1/admin/analytics/groups":
                self._send_json(HTTPStatus.OK, admin_q.analytics_groups(days=qint("days", 30), limit=qint("limit", 15)))
                return
            if p == "/v1/admin/groups/counts":
                self._send_json(HTTPStatus.OK, admin_q.groups_counts())
                return
            if p == "/v1/admin/groups/detail":
                self._send_json(HTTPStatus.OK, admin_q.group_detail(qstr("group_id")))
                return
            if p == "/v1/admin/tools":
                self._send_json(HTTPStatus.OK, admin_q.tools_stats_and_audit(
                    days=qint("days", 7), tool=qstr("tool"), status=qstr("status"), limit=qint("limit", 200),
                ))
                return
            if p == "/v1/admin/members":
                self._send_json(HTTPStatus.OK, admin_q.search_members(q=qstr("q"), limit=qint("limit", 500)))
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})

        def do_POST(self) -> None:
            try:
                body = self._read_json()
            except Exception as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                return

            if self.path.startswith("/v1/models/switch"):
                raw_p = str(body.get("provider") or "").strip().lower()
                alias_map = {"fm-codex": "codex", "codex": "codex", "gpt": "codex", "agy": "agy", "agy-acp": "agy", "gemini": "agy"}
                target = alias_map.get(raw_p, "deepseek" if "deepseek" in raw_p else "")
                if target not in ("agy", "codex", "deepseek"):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": f"unsupported provider: {raw_p}"})
                    return
                updates: dict[str, Any] = {"primary_provider": target}
                cfg.primary_provider = target
                mid = str(body.get("model_id") or "").strip()
                eff = str(body.get("effort") or "").strip().lower()
                if mid:
                    if target == "agy":
                        cfg.agy_model = mid
                        updates["agy_model"] = mid
                    elif target == "codex":
                        cfg.codex_model = mid
                        updates["codex_model"] = mid
                    else:
                        cfg.deepseek_model = mid
                        updates["deepseek_model"] = mid
                if eff:
                    cfg.reasoning_effort = eff
                    updates["reasoning_effort"] = eff
                save_runtime_overrides(updates)
                self._send_json(HTTPStatus.OK, {
                    "ok": True,
                    "primary_provider": target,
                    "model_id": mid,
                    "effort": eff,
                    "via": "fmbot",
                })
                return
            if self.path.startswith("/v1/ask"):
                txt = str(body.get("prompt") or body.get("text") or "").strip()
                if not txt:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "prompt required"})
                    return
                raw_turns = body.get("max_turns")
                try:
                    max_turns = int(raw_turns) if raw_turns not in (None, "") else None
                except (TypeError, ValueError, OverflowError):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "max_turns must be an integer"})
                    return
                res = react.run(
                    txt,
                    conv_key=str(body.get("conv_key") or "api_default"),
                    is_owner=bool(body.get("is_owner", True)),
                    source=str(body.get("platform") or body.get("source") or "qq"),
                    max_turns=max_turns,
                    tier=str(body.get("tier") or "smart"),
                    chat_kind=str(body.get("chat_kind") or "private"),
                    chat_id=str(body.get("chat_id") or ""),
                    sender_id=str(body.get("sender_id") or ""),
                    is_humanlike_override=body.get("humanlike") if "humanlike" in body else None,
                )
                self._send_json(HTTPStatus.OK, res)
                return

            if self.path.startswith("/v1/autonomy/tick"):
                res = autonomy.tick(force=bool(body.get("force", True)))
                self._send_json(HTTPStatus.OK, res)
                return

            if self.path.startswith("/v1/humanlike"):
                res = tools.humanlike.set_enabled(
                    str(body.get("chat_kind") or "private"),
                    str(body.get("chat_id") or ""),
                    bool(body.get("enabled", True)),
                    scope_override=str(body.get("scope") or ""),
                )
                self._send_json(HTTPStatus.OK, res)
                return
            if self.path.startswith("/v1/goals"):
                g = store.add_goal(
                    str(body.get("title") or ""),
                    str(body.get("instruction") or ""),
                    int(body.get("interval_min") or 60),
                )
                self._send_json(HTTPStatus.OK, {"ok": True, "goal": g})
                return

            if self.path.startswith("/v1/approvals/decide"):
                aid = str(body.get("id") or "")
                approve = bool(body.get("approve", False))
                dec = store.decide_approval(aid, approve)
                if not dec:
                    self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "approval not found"})
                    return
                applied = None
                if approve and dec.get("kind") == "forge_skill":
                    p = dec.get("payload") or {}
                    applied = tools.forge.save_skill(
                        str(p.get("name") or ""),
                        str(p.get("description") or ""),
                        p.get("parameters") or {},
                        str(p.get("code") or ""),
                        test_args=p.get("test_args") or {},
                        author="approved_agent",
                    )
                elif approve and dec.get("kind") == "code_action":
                    p = dec.get("payload") or {}
                    applied = tools.coder.execute_approved_action(p)
                self._send_json(HTTPStatus.OK, {"ok": True, "decision": dec, "applied": applied})
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})

    return ThreadingHTTPServer((cfg.host, cfg.port), Handler)
