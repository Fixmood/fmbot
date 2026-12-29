"""HTTP Control Plane for FMBot (:18800)."""
from __future__ import annotations

import hmac
import json
import threading
import time
import uuid
from http import HTTPStatus
from urllib.parse import parse_qs, urlparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .autonomy import AutonomyEngine
from .config import BotConfig, CredentialVault
from .react import ReactEngine
from .admin_queries import AdminQueryService
from .behavior_admin import BehaviorError, handle as behavior_handle
from .store import StateStore
from .model_management import manage_models, selected_model
from .tools import ToolRegistry


def create_http_server(
    cfg: BotConfig,
    vault: CredentialVault,
    store: StateStore,
    tools: ToolRegistry,
    react: ReactEngine,
    autonomy: AutonomyEngine,
    plugin_host=None,
) -> ThreadingHTTPServer:
    admin_q = AdminQueryService(store)

    def _model_fields() -> dict:
        """health/config 统一模型口径：选中档案(smart)为准，cfg 只作兜底。

        此前 agy_model 直报 cfg 的旧值 gemini-4-hydrogen-medium，与选中档案/
        agy 桥实际回复的 gemini-4-neon-medium 对不上，各页面口径不一致。
        """
        sel = selected_model(store, "smart") or {}
        provider = str(sel.get("provider") or cfg.primary_provider or "agy")
        cfg_model = {"agy": getattr(cfg, "agy_model", "") or "gemini-4-neon-medium",
                     "codex": getattr(cfg, "codex_model", "gpt-6.2-sol"),
                     "deepseek": getattr(cfg, "deepseek_model", "deepseek-chat")}.get(provider, "")
        model = str(sel.get("model") or cfg_model or "")
        effort = str(sel.get("effort") or "")
        if not effort:
            for _suf in ("low", "medium", "high"):
                if model.lower().endswith("-" + _suf):
                    effort = _suf
                    break
        return {
            "primary_provider": provider,
            "active_model": model,
            "agy_model": model if provider == "agy" else (getattr(cfg, "agy_model", "") or "gemini-4-neon-medium"),
            "codex_model": model if provider == "codex" else getattr(cfg, "codex_model", "gpt-6.2-sol"),
            "deepseek_model": model if provider == "deepseek" else getattr(cfg, "deepseek_model", "deepseek-chat"),
            "reasoning_effort": effort or getattr(cfg, "reasoning_effort", ""),
        }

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

        def _service_authorized(self) -> bool:
            authorization = getattr(self, "headers", {}).get("Authorization", "")
            return bool(vault.service_token) and hmac.compare_digest(
                authorization.encode(), f"Bearer {vault.service_token}".encode(),
            )

        def _model_action(self, body: dict) -> None:
            result = tools.execute("chat_model_manage", body, {"is_owner": True})
            self._send_json(HTTPStatus.OK if result.get("ok") else HTTPStatus.BAD_REQUEST, result)

        def do_GET(self) -> None:
            path = urlparse(self.path)
            if path.path in ("/v1/models", "/v1/models/quota"):
                if not self._service_authorized():
                    self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "service authorization required"})
                    return
                if path.path == "/v1/models/quota":
                    target = parse_qs(path.query).get("target", ["all"])[0]
                    result = tools.execute("account_balance", {"target": target}, {"is_owner": True})
                    self._send_json(HTTPStatus.OK if result.get("ok") else HTTPStatus.BAD_REQUEST, result)
                else:
                    self._model_action({"action": "status"})
                return
            if self.path.startswith("/v1/plugins/qzone/status"):
                plugin = (plugin_host.plugins.get("qzone")
                          if plugin_host is not None else None)
                if plugin is None:
                    self._send_json(HTTPStatus.NOT_FOUND,
                                    {"ok": False, "error": "qzone plugin not loaded"})
                    return
                self._send_json(HTTPStatus.OK, plugin.status())
                return
            if self.path.startswith("/v1/plugins/bili-scroll/status"):
                plugin = (plugin_host.plugins.get("bili-scroll")
                          if plugin_host is not None else None)
                if plugin is None:
                    self._send_json(HTTPStatus.NOT_FOUND,
                                    {"ok": False, "error": "bili-scroll plugin not loaded"})
                    return
                self._send_json(HTTPStatus.OK, plugin.status())
                return
            if self.path.startswith("/v1/plugins/group-daily/status"):
                plugin = (plugin_host.plugins.get("group-daily")
                          if plugin_host is not None else None)
                if plugin is None:
                    self._send_json(HTTPStatus.NOT_FOUND,
                                    {"ok": False, "error": "group-daily plugin not loaded"})
                    return
                self._send_json(HTTPStatus.OK, plugin.status())
                return
            if self.path.startswith("/health"):
                self._send_json(HTTPStatus.OK, {
                    "ok": True,
                    "service": "fmbot",
                    **_model_fields(),
                    "onebot_enabled": cfg.onebot_enabled,
                    "active_groups": cfg.active_groups,
                    "custom_skills": len(tools.forge.list_skills()),
                    "active_goals": len(store.list_goals("active")),
                    "pending_approvals": len(store.list_approvals("pending")),
                    "social_pending": store.social_pending_count(),
                    "disabled_tools": sorted(store.tool_disabled().keys()),
                    "humanlike_scopes": tools.humanlike.all_scopes(),
                    "matrix_enabled": cfg.matrix_enabled,
                    "matrix_active_rooms": cfg.matrix_active_rooms,
                    "matrix_qq_bridges": cfg.matrix_qq_bridges,
                })
                return
            if self.path.startswith("/v1/reflections"):
                self._send_json(HTTPStatus.OK, {"ok": True, "reflections": tools.forge.recent_reflections(20)})
                return
            if self.path.startswith("/v1/hot-config"):
                if not self._service_authorized():
                    self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "service authorization required"})
                    return
                self._send_json(HTTPStatus.OK, {"ok": True, "config": store.get_hot_config()})
                return
            if self.path.startswith("/v1/logs"):
                if not self._service_authorized():
                    self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "service authorization required"})
                    return
                import subprocess as _sp
                _qs = parse_qs(urlparse(self.path).query)
                _tail = max(1, min(500, int((_qs.get("tail") or ["80"])[0] or 80)))
                _grep = str((_qs.get("grep") or [""])[0] or "")[:120]
                try:
                    _out = _sp.run(["journalctl", "-u", "fmbot", "-n", str(_tail * 3 if _grep else _tail),
                                    "--no-pager", "-o", "short-iso"],
                                   capture_output=True, text=True, timeout=10)
                    _lines = (_out.stdout or "").splitlines()
                except Exception as _exc:
                    _lines = [f"journalctl failed: {type(_exc).__name__}"]
                if _grep:
                    _lines = [ln for ln in _lines if _grep.lower() in ln.lower()]
                _lines = [ln[:400] + ("…" if len(ln) > 400 else "") for ln in _lines[-_tail:]]
                self._send_json(HTTPStatus.OK, {"ok": True, "container": "fmbot.service",
                                                "lines": _lines, "count": len(_lines)})
                return
            if self.path.startswith("/v1/skills"):
                _dis = store.tool_disabled(); _stats = store.tool_stats()
                _custom = []
                for _sk in tools.forge.list_skills():
                    _st = _stats.get(_sk.get("name")) or {}
                    _custom.append({**_sk, "enabled": _sk.get("name") not in _dis,
                        "calls": int(_st.get("calls") or 0), "ok_calls": int(_st.get("ok") or 0),
                        "fail_calls": int(_st.get("fail") or 0), "success_rate": _st.get("success_rate"),
                        "last_call_at": float(_st.get("last_at") or 0) or None, "recent_calls": _st.get("recent") or [], "daily7": _st.get("daily7") or [0]*7})
                self._send_json(HTTPStatus.OK, {"ok": True, "skills": _custom, "builtin_skills": tools.builtin_skills()})
                return
            if self.path.startswith("/v1/social"):
                _qs = parse_qs(urlparse(self.path).query)
                self._send_json(HTTPStatus.OK, {"ok": True, "events": store.list_social_events(_qs.get("status",[""])[0], int(_qs.get("limit",["100"])[0] or 100)),
                    "pending": store.social_pending_count()})
                return
            if self.path.startswith("/v1/registry"):
                _groups = {}
                for _k, _v in store.kv_prefix("group_registry:").items():
                    try: _groups[_k.split(":",1)[1]] = json.loads(_v["value"] or "{}")
                    except Exception: pass
                _friends = {}
                for _k, _v in store.kv_prefix("friend_registry:").items():
                    try: _friends[_k.split(":",1)[1]] = json.loads(_v["value"] or "{}")
                    except Exception: pass
                self._send_json(HTTPStatus.OK, {"ok": True, "groups": _groups, "friends": _friends})
                return
            if self.path.startswith("/v1/sync/status"):
                _last = store.get_kv("sync:last_reconcile","")
                try: _last_d = json.loads(_last) if _last else {}
                except Exception: _last_d = {}
                self._send_json(HTTPStatus.OK, {"ok": True, "last_reconcile": _last_d,
                    "social_pending": store.social_pending_count(),
                    "pending_approvals": len(store.list_approvals("pending")),
                    "active_groups": cfg.active_groups, "active_users": cfg.active_users})
                return
            if self.path.startswith("/v1/goals"):
                self._send_json(HTTPStatus.OK, {"ok": True, "goals": store.list_goals()})
                return
            if self.path.startswith("/v1/approvals"):
                self._send_json(HTTPStatus.OK, {"ok": True, "approvals": store.list_approvals()})
                return
            if self.path.startswith("/v1/traces"):
                _qs = parse_qs(urlparse(self.path).query)
                try:
                    _lim = int(_qs.get("limit", ["25"])[0] or 25)
                except (TypeError, ValueError):
                    _lim = 25
                try:
                    _off = int(_qs.get("offset", ["0"])[0] or 0)
                except (TypeError, ValueError):
                    _off = 0
                self._send_json(HTTPStatus.OK, {"ok": True, **store.traces_page(_lim, _off)})
                return
            if self.path.startswith("/v1/humanlike"):
                self._send_json(HTTPStatus.OK, {"ok": True, "scopes": tools.humanlike.all_scopes(force=True)})
                return
            if path.path.startswith("/v1/behavior"):
                try:
                    self._send_json(HTTPStatus.OK, behavior_handle(
                        store, cfg, path.path.removeprefix("/v1/behavior").strip("/"),
                        None, parse_qs(path.query)))
                except BehaviorError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                return
            if self.path.startswith("/v1/config"):
                self._send_json(HTTPStatus.OK, {
                    "ok": True,
                    "host": cfg.host,
                    "port": cfg.port,
                    **_model_fields(),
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
            if p == "/v1/admin/messages/context":
                self._send_json(HTTPStatus.OK, admin_q.context_messages(
                    chat=qstr("chat"), ts=qstr("ts"), sender=qstr("sender"),
                    prompt=qstr("prompt"), span=qint("span", 25),
                    duration_ms=qint("duration_ms", 0),
                ))
                return
            if p == "/v1/admin/messages":
                self._send_json(HTTPStatus.OK, admin_q.query_messages(
                    q=qstr("q"),
                    chat=qstr("chat"),
                    days=qint("days", 0),
                    limit=qint("limit", 100),
                    offset=qint("offset", 0),
                    has_images=qstr("has_images").lower() in ("1", "true", "yes"),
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
            if p == "/v1/admin/daily-work":
                try:
                    _s=float(qstr("start","0")); _e=float(qstr("end","0"))
                except ValueError:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "start/end 必须是时间戳"}); return
                self._send_json(HTTPStatus.OK, {"ok": True, **store.daily_work(_s,_e,qstr("group_id"))})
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

            if not isinstance(body, dict):
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "JSON object required"})
                return
            if self.path.startswith("/v1/plugins/qzone/"):
                plugin = (plugin_host.plugins.get("qzone")
                          if plugin_host is not None else None)
                if plugin is None:
                    self._send_json(HTTPStatus.NOT_FOUND,
                                    {"ok": False, "error": "qzone plugin not loaded"})
                    return
                action = urlparse(self.path).path.removeprefix(
                    "/v1/plugins/qzone/").strip("/")
                try:
                    if action == "publish":
                        res = plugin.publish(
                            content=str(body.get("content") or ""),
                            image_url=str(body.get("image_url") or ""),
                            with_selfie=bool(body.get("with_selfie", False)),
                            scene_prompt=str(body.get("scene_prompt") or ""),
                            ugc_right=int(body.get("ugc_right") or 1),
                            source=str(body.get("source") or "admin"),
                            no_person=bool(body.get("no_person", False)),
                            pose_phase=str(body.get("pose_phase") or ""),
                            slot=str(body.get("slot") or ""))
                    elif action == "auto":
                        ur = body.get("ugc_right")
                        res = plugin.auto_once(
                            force=bool(body.get("force", True)),
                            ugc_right_override=int(ur) if ur is not None else None)
                    elif action == "interact":
                        res = plugin.interact_once()
                    elif action == "interact-action":
                        res = plugin.interact_action(
                            str(body.get("action") or ""), str(body.get("tid") or ""),
                            str(body.get("target_uin") or ""),
                            str(body.get("content") or ""))
                    elif action == "read":
                        res = {"ok": True, "text": plugin.read(
                            str(body.get("target_uin") or ""),
                            mode=str(body.get("mode") or "msg_list"),
                            limit=int(body.get("limit") or 8))}
                    else:
                        self._send_json(HTTPStatus.NOT_FOUND,
                                        {"ok": False, "error": f"unknown qzone action {action}"})
                        return
                except Exception as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST,
                                    {"ok": False, "error": f"{type(exc).__name__}: {exc}"})
                    return
                self._send_json(HTTPStatus.OK if res.get("ok") else HTTPStatus.BAD_REQUEST, res)
                return
            if self.path.startswith("/v1/plugins/bili-scroll/"):
                plugin = (plugin_host.plugins.get("bili-scroll")
                          if plugin_host is not None else None)
                if plugin is None:
                    self._send_json(HTTPStatus.NOT_FOUND,
                                    {"ok": False, "error": "bili-scroll plugin not loaded"})
                    return
                action = urlparse(self.path).path.removeprefix(
                    "/v1/plugins/bili-scroll/").strip("/")
                try:
                    res = plugin.handle(action, body)
                except (ValueError, PermissionError, RuntimeError) as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST,
                                    {"ok": False, "error": str(exc)})
                    return
                except Exception as exc:
                    self._send_json(HTTPStatus.BAD_GATEWAY,
                                    {"ok": False, "error": f"{type(exc).__name__}: {exc}"})
                    return
                self._send_json(HTTPStatus.OK, res)
                return
            if self.path.startswith("/v1/plugins/group-daily/"):
                plugin = (plugin_host.plugins.get("group-daily")
                          if plugin_host is not None else None)
                if plugin is None:
                    self._send_json(HTTPStatus.NOT_FOUND,
                                    {"ok": False, "error": "group-daily plugin not loaded"})
                    return
                action = urlparse(self.path).path.removeprefix(
                    "/v1/plugins/group-daily/").strip("/")
                try:
                    res = plugin.handle(action, body)
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST,
                                    {"ok": False, "error": str(exc)})
                    return
                except Exception as exc:
                    self._send_json(HTTPStatus.BAD_GATEWAY,
                                    {"ok": False, "error": f"{type(exc).__name__}: {exc}"})
                    return
                self._send_json(HTTPStatus.OK, res)
                return
            if self.path.startswith("/v1/hot-config"):
                if not self._service_authorized():
                    self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "service authorization required"})
                    return
                self._send_json(HTTPStatus.OK, {"ok": True, "config": store.set_hot_config(body)})
                return
                return
            if self.path.startswith("/v1/reflections"):
                if not self._service_authorized():
                    self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "service authorization required"})
                    return
                lesson = str(body.get("lesson") or "").strip()[:600]
                if not lesson:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "lesson required"})
                    return
                existing = {str(r.get("lesson") or "") for r in tools.forge.recent_reflections(50)}
                if lesson in existing:
                    self._send_json(HTTPStatus.OK, {"ok": True, "duplicate": True})
                    return
                res = tools.forge.record_reflection(lesson, category=str(body.get("category") or "auto_diag")[:40],
                                                    skill_name=str(body.get("skill_name") or "")[:60])
                self._send_json(HTTPStatus.OK, {"ok": True, "reflection": res})
                return

            if self.path in ("/v1/models", "/v1/models/switch"):
                if not self._service_authorized():
                    self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "service authorization required"})
                    return
                if self.path == "/v1/models":
                    self._model_action(body)
                else:
                    raw = str(body.get("provider") or "").strip().lower()
                    provider = {"gpt": "codex", "fm-codex": "codex", "gemini": "agy", "agy-acp": "agy"}.get(raw, raw)
                    if "deepseek" in provider:
                        provider = "deepseek"
                    model = str(body.get("model_id") or "").strip()
                    if provider == "codex":
                        model = "fm-codex"
                    if not model and provider in ("agy", "codex", "deepseek", "apifuli"):
                        model = getattr(cfg, f"{provider}_model") or ("gemini-4-hydrogen-medium" if provider == "agy" else provider)
                        if provider == "codex":
                            model = "fm-codex"
                    result = manage_models(cfg, vault, store, {"action": "switch", "name": "http-smart",
                                           "slot": "smart", "provider": provider, "model": model,
                                           "effort": str(body.get("effort") or "").strip().lower()})
                    if result.get("ok"):
                        result.update(primary_provider=provider, model_id=model, via="fmbot")
                    self._send_json(HTTPStatus.OK if result.get("ok") else HTTPStatus.BAD_REQUEST, result)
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
                # Transport adapters establish identity themselves. HTTP callers need
                # the existing service credential before supplying a scoped identity.
                trusted = self._service_authorized()
                if not trusted and any(body.get(key) for key in ("chat_id", "sender_id", "is_owner")):
                    self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "scoped chat requests require service authorization"})
                    return
                _mp = body.get("model") if trusted and isinstance(body.get("model"), dict) else None
                _profile = None
                if _mp:
                    _prov = str(_mp.get("provider") or "").strip().lower()
                    _prov = {"gemini": "agy", "agy-acp": "agy", "gpt": "codex", "fm-codex": "codex"}.get(_prov, _prov)
                    if "deepseek" in _prov: _prov = "deepseek"
                    _model = str(_mp.get("model") or "").strip()[:80]
                    if _prov in ("agy", "codex", "deepseek", "apifuli") and _model and all(c.isalnum() or c in "._-/:" for c in _model):
                        _profile = {"provider": _prov, "model": _model, "effort": str(_mp.get("effort") or "").strip().lower()[:20]}
                res = react.run(
                    txt,
                    conv_key=str(body.get("conv_key") or "api_default") if trusted else f"api_anonymous_{uuid.uuid4().hex}",
                    is_owner=trusted and bool(body.get("is_owner", True)),
                    source=str(body.get("platform") or body.get("source") or "qq") if trusted else "api",
                    max_turns=max_turns,
                    tier=str(body.get("tier") or "smart"),
                    chat_kind=str(body.get("chat_kind") or "private") if trusted else "private",
                    chat_id=str(body.get("chat_id") or "") if trusted else "",
                    sender_id=str(body.get("sender_id") or "") if trusted else "",
                    is_humanlike_override=body.get("humanlike") if trusted else False,
                    model_profile=_profile,
                )
                self._send_json(HTTPStatus.OK, res)
                return

            if self.path.startswith("/v1/autonomy/tick"):
                res = autonomy.tick(force=bool(body.get("force", True)))
                if isinstance(res, dict) and "checked" not in res:
                    res["checked"] = len(store.list_goals("active"))
                self._send_json(HTTPStatus.OK, res)
                return

            if urlparse(self.path).path.startswith("/v1/behavior"):
                try:
                    res = behavior_handle(
                        store, cfg,
                        urlparse(self.path).path.removeprefix("/v1/behavior").strip("/"),
                        body, {})
                except BehaviorError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                    return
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
            if self.path.startswith("/v1/skills/toggle"):
                _name = str(body.get("name") or "").strip()
                _known = {b["name"] for b in tools.builtin_skills()} | {str(x.get("name")) for x in tools.forge.list_skills()}
                if _name not in _known:
                    self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": f"未知技能：{_name}"}); return
                if _name in ("tool_enable",) and not bool(body.get("enabled", True)):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "tool_enable 是工具标签入口，禁用会导致线程无法启用工具，已拦截。"}); return
                _res = store.set_tool_enabled(_name, bool(body.get("enabled", True)), actor=str(body.get("actor") or "admin"))
                self._send_json(HTTPStatus.OK, _res); return
            if self.path.startswith("/v1/goals/complete"):
                _gid = str(body.get("id") or "").strip()
                _ok = store.update_goal(_gid, status="completed", touched=True) if _gid else False
                self._send_json(HTTPStatus.OK if _ok else HTTPStatus.NOT_FOUND, {"ok": bool(_ok), "id": _gid}); return
            if self.path.startswith("/v1/goals/delete"):
                _gid = str(body.get("id") or "").strip()
                _ok = store.delete_goal(_gid) if _gid else False
                self._send_json(HTTPStatus.OK if _ok else HTTPStatus.NOT_FOUND, {"ok": bool(_ok), "id": _gid}); return
            if self.path.startswith("/v1/goals/update"):
                _g = store.edit_goal(str(body.get("id") or ""), title=body.get("title"),
                    instruction=body.get("instruction"), interval_min=body.get("interval_min", body.get("interval_minutes")), status=body.get("status"))
                self._send_json(HTTPStatus.OK if _g else HTTPStatus.BAD_REQUEST,
                    {"ok": bool(_g), "goal": _g} if _g else {"ok": False, "error": "目标不存在或字段不合法"}); return
            if self.path.startswith("/v1/approvals/create"):
                _a = store.create_approval(str(body.get("kind") or "manual_test"), str(body.get("title") or "后台模拟审批")[:200],
                    body.get("payload") if isinstance(body.get("payload"), dict) else {"simulated": True}, str(body.get("conv_key") or "admin"))
                self._send_json(HTTPStatus.OK, {"ok": True, "approval": _a}); return
            if self.path.startswith("/v1/social/simulate"):
                _kind = str(body.get("kind") or "friend_request")
                _ev = store.add_social_event(_kind, status="pending",
                    user_id=str(body.get("user_id") or "10001"), user_name=str(body.get("user_name") or "模拟用户"),
                    group_id=str(body.get("group_id") or ""), group_name=str(body.get("group_name") or ""),
                    flag=f"sim-{uuid.uuid4().hex[:10]}", sub_type=str(body.get("sub_type") or ""),
                    source="simulate", detail=str(body.get("detail") or "后台模拟事件（不会发送真实请求）"),
                    payload={"simulated": True}, simulated=True)
                self._send_json(HTTPStatus.OK, {"ok": True, "event": _ev}); return
            if self.path.startswith("/v1/social/decide"):
                _eid = str(body.get("id") or ""); _approve = bool(body.get("approve"))
                _ev = store.get_social_event(_eid)
                if not _ev or _ev.get("status") != "pending":
                    self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "待审事件不存在或已处理"}); return
                _applied = None
                if _ev["kind"] == "group_joined_inactive" and str(_ev.get("group_id") or "").isdigit():
                    _gid9 = str(_ev["group_id"])
                    try: _prev9 = json.loads(store.get_kv(f"group_registry:{_gid9}") or "{}")
                    except Exception: _prev9 = {}
                    _prev9.update({"group_id": _gid9, "name": _prev9.get("name") or _ev.get("group_name") or "",
                                   "active": bool(_approve), "updated_at": time.time()})
                    store.set_kv(f"group_registry:{_gid9}", json.dumps(_prev9, ensure_ascii=False))
                    if _approve and _gid9 not in cfg.active_groups:
                        cfg.active_groups.append(_gid9)
                        try:
                            from .config import save_runtime_overrides as _sro9
                            _sro9({"active_groups": list(cfg.active_groups)})
                        except Exception:
                            pass
                    _applied = {"activated": bool(_approve)}
                if not _ev.get("simulated") and _ev.get("flag"):
                    _act = None; _params = {}
                    if _ev["kind"] == "friend_request":
                        _act = "set_friend_add_request"; _params = {"flag": _ev["flag"], "approve": _approve, "remark": str(body.get("remark") or "")}
                    elif _ev["kind"] == "group_invite":
                        _act = "set_group_add_request"; _params = {"flag": _ev["flag"], "sub_type": _ev.get("sub_type") or "invite", "approve": _approve, "reason": str(body.get("reason") or "")}
                    if _act:
                        if not callable(getattr(tools, "ws_action", None)):
                            self._send_json(HTTPStatus.BAD_GATEWAY, {"ok": False, "error": "OneBot 未连接，无法执行真实审批"}); return
                        _applied = tools.ws_action(_act, _params)
                        if (not isinstance(_applied, dict) or _applied.get("status") != "ok") and _ev["kind"] == "group_invite":
                            # SnowLuma canonical slreq flag can carry a sequence QQ rejects
                            # (OIDB 120161001); legacy flag re-derives via invite card/inbox.
                            _legacy = "invite:%s:%s" % (_ev.get("group_id") or "", _ev.get("user_id") or "")
                            _retry = tools.ws_action(_act, {**_params, "flag": _legacy})
                            if isinstance(_retry, dict) and _retry.get("status") == "ok":
                                _applied = _retry
                        if not isinstance(_applied, dict) or _applied.get("status") != "ok":
                            _word = str((_applied or {}).get("wording") or "") if isinstance(_applied, dict) else ""
                            _human = "QQ 侧拒绝了这次批准（邀请可能已失效或被处理），请让对方重新邀请，或在 QQ 里手动同意" if "120161001" in _word or "handle async" in _word else "批准没执行成功，请稍后重试；一直不行就让对方重新邀请"
                            self._send_json(HTTPStatus.BAD_GATEWAY, {"ok": False, "error": _human, "applied": _applied}); return
                        if _approve and _ev["kind"] == "group_invite" and str(_ev.get("group_id") or "").isdigit():
                            _gid2 = str(_ev["group_id"])
                            store.set_kv(f"group_registry:{_gid2}", json.dumps(
                                {"group_id": _gid2, "name": _ev.get("group_name") or "", "source": "admin_approved_invite",
                                 "active": True, "registered_at": time.time(), "updated_at": time.time()}, ensure_ascii=False))
                            if _gid2 not in cfg.active_groups:
                                cfg.active_groups.append(_gid2)
                                try:
                                    from .config import save_runtime_overrides as _sro
                                    _sro({"active_groups": list(cfg.active_groups)})
                                except Exception:
                                    pass
                        if _approve and _ev["kind"] == "friend_request" and str(_ev.get("user_id") or "").isdigit():
                            store.set_kv(f"friend_registry:{_ev['user_id']}", json.dumps(
                                {"user_id": str(_ev["user_id"]), "nickname": _ev.get("user_name") or "", "source": "admin_approved",
                                 "updated_at": time.time()}, ensure_ascii=False))
                if _approve and not _ev.get("simulated") and _ev["kind"] in ("group_invite", "friend_request"):
                    _ik2 = ("intro_sent:group:" + str(_ev.get("group_id") or "")) if _ev["kind"] == "group_invite" else ("intro_sent:friend:" + str(_ev.get("user_id") or ""))
                    if not store.get_kv(_ik2):
                        store.set_kv(_ik2, str(time.time()))
                        try:
                            if _ev["kind"] == "group_invite":
                                tools.ws_action("send_group_msg", {"group_id": int(_ev["group_id"]),
                                    "message": "大家好，我是 FM。@我 就能聊天，也能发文、存图、点赞，群里有事喊我就行。"})
                            else:
                                tools.ws_action("send_private_msg", {"user_id": int(_ev["user_id"]),
                                    "message": "你好，我是 FM。以后想聊天、查东西、发文存图，直接私聊我就行。"})
                        except Exception:
                            pass
                _dec = store.decide_social_event(_eid, "approved" if _approve else "rejected",
                    decided_by=str(body.get("actor") or "admin"),
                    detail=("模拟事件已" + ("批准" if _approve else "拒绝") + "（未发送真实请求）") if _ev.get("simulated") else "")
                self._send_json(HTTPStatus.OK, {"ok": True, "event": _dec, "applied": _applied}); return
            if self.path.startswith("/v1/sync/reconcile"):
                _result = {"ok": True, "groups_seen": 0, "groups_registered": 0, "groups_renamed": 0,
                           "friends_seen": 0, "friends_registered": 0, "errors": [], "at": time.time(),
                           "simulated": bool(body.get("simulate"))}
                if body.get("simulate"):
                    _result["note"] = "模拟对账：未调用 OneBot，未改动真实数据"
                    store.set_kv("sync:last_reconcile_sim", json.dumps(_result, ensure_ascii=False))
                    self._send_json(HTTPStatus.OK, _result); return
                if not callable(getattr(tools, "ws_action", None)):
                    self._send_json(HTTPStatus.BAD_GATEWAY, {"ok": False, "error": "OneBot 未连接"}); return
                try:
                    _gr = tools.ws_action("get_group_list", {})
                    _glist = _gr.get("data") if isinstance(_gr, dict) else None
                    if isinstance(_glist, list):
                        _result["groups_seen"] = len(_glist)
                        for _g in _glist:
                            if not isinstance(_g, dict): continue
                            _gid3 = str(_g.get("group_id") or ""); _gname = str(_g.get("group_name") or "")
                            if not _gid3.isdigit(): continue
                            _prev = {}
                            try: _prev = json.loads(store.get_kv(f"group_registry:{_gid3}") or "{}")
                            except Exception: _prev = {}
                            _active = bool(_prev.get("active")) or _gid3 in cfg.active_groups
                            if not _prev: _result["groups_registered"] += 1
                            elif _gname and _prev.get("name") != _gname: _result["groups_renamed"] += 1
                            store.set_kv(f"group_registry:{_gid3}", json.dumps(
                                {"group_id": _gid3, "name": _gname or _prev.get("name") or "",
                                 "source": _prev.get("source") or "sync_reconcile", "active": _active,
                                 "member_count": _g.get("member_count"), "registered_at": _prev.get("registered_at") or time.time(),
                                 "updated_at": time.time()}, ensure_ascii=False))
                            # clear stale pending invite for joined group
                    else:
                        _result["errors"].append(f"get_group_list: {_gr}")
                except Exception as _e:
                    _result["errors"].append(f"groups: {_e}")
                try:
                    _fr = tools.ws_action("get_friend_list", {})
                    _flist = _fr.get("data") if isinstance(_fr, dict) else None
                    if isinstance(_flist, list):
                        _result["friends_seen"] = len(_flist)
                        for _f in _flist:
                            if not isinstance(_f, dict): continue
                            _uid = str(_f.get("user_id") or "")
                            if not _uid.isdigit(): continue
                            if not store.get_kv(f"friend_registry:{_uid}"): _result["friends_registered"] += 1
                            store.set_kv(f"friend_registry:{_uid}", json.dumps(
                                {"user_id": _uid, "nickname": str(_f.get("nickname") or ""),
                                 "remark": str(_f.get("remark") or ""), "source": "sync_reconcile",
                                 "updated_at": time.time()}, ensure_ascii=False))
                    else:
                        _result["errors"].append(f"get_friend_list: {_fr}")
                except Exception as _e:
                    _result["errors"].append(f"friends: {_e}")
                _result["ok"] = not _result["errors"]
                store.set_kv("sync:last_reconcile", json.dumps(_result, ensure_ascii=False))
                self._send_json(HTTPStatus.OK, _result); return
            if self.path.startswith("/v1/goals"):
                if not str(body.get("title") or "").strip() or not str(body.get("instruction") or "").strip():
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "标题和指令不能为空"}); return
                try:
                    _iv = int(body.get("interval_min") or body.get("interval_minutes") or 60)
                except Exception:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "周期必须是数字"}); return
                if _iv < 5 or _iv > 10080:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "周期需在 5–10080 分钟"}); return
                g = store.add_goal(
                    str(body.get("title") or ""),
                    str(body.get("instruction") or ""),
                    _iv,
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
