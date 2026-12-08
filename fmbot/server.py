"""HTTP Control Plane for FMBot (:18800)."""
from __future__ import annotations

import json
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .autonomy import AutonomyEngine
from .config import BotConfig, CredentialVault
from .react import ReactEngine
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
                self._send_json(HTTPStatus.OK, {"ok": True, "skills": tools.forge.list_skills()})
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
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})

        def do_POST(self) -> None:
            try:
                body = self._read_json()
            except Exception as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                return

            if self.path.startswith("/v1/ask"):
                txt = str(body.get("prompt") or body.get("text") or "").strip()
                if not txt:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "prompt required"})
                    return
                res = react.run(
                    txt,
                    conv_key=str(body.get("conv_key") or "api_default"),
                    is_owner=bool(body.get("is_owner", True)),
                    source=str(body.get("platform") or body.get("source") or "qq"),
                    max_turns=int(body.get("max_turns") or 10),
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
                self._send_json(HTTPStatus.OK, {"ok": True, "decision": dec, "applied": applied})
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})

    return ThreadingHTTPServer((cfg.host, cfg.port), Handler)
