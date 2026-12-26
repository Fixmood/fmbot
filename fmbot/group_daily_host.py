"""群日报插件的 FM 宿主注入：归档读取/模型/存档走 fm-domain 网关，
自动账本指回既有 digest-auto.json（与旧 admin 自动循环同一份，无损迁移）。

群号解析、机器人过滤、group_digests 存档、apifuli/agy 模型链与密钥
都留在 fm-domain 核心侧，插件只拿 digest_gateway 能力。
"""
from __future__ import annotations

import json
import os
import threading
import urllib.request
from pathlib import Path

from .plugin_api import PluginContext

_AUTO_STATE = Path(os.environ.get(
    "FM_DIGEST_AUTO_STATE", "/opt/fm-admin/data/digest-auto.json"))
_lock = threading.Lock()


def _post_json(url: str, payload: dict, timeout_s: float) -> dict:
    req = urllib.request.Request(
        url, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"}, method="POST")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=timeout_s) as resp:
        data = json.loads(resp.read().decode("utf-8", "ignore") or "{}")
    return data if isinstance(data, dict) else {}


def _auto_state() -> dict:
    try:
        data = json.loads(_AUTO_STATE.read_text(encoding="utf-8"))
    except Exception:
        data = {}
    if not isinstance(data, dict):
        data = {}
    return {"ok": True, "date": str(data.get("date") or ""),
            "at": str(data.get("at") or "")}


def _auto_mark(params: dict) -> dict:
    done = {"date": str(params.get("date") or ""), "at": str(params.get("at") or "")}
    with _lock:
        _AUTO_STATE.parent.mkdir(parents=True, exist_ok=True)
        tmp = _AUTO_STATE.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(done, ensure_ascii=False), encoding="utf-8")
        tmp.replace(_AUTO_STATE)
    return {"ok": True, **done}


def group_daily_context(cfg, config, data_dir, kv) -> PluginContext:
    base = str(getattr(cfg, "domain_url", "http://172.20.0.4:8077")).rstrip("/")

    def gateway(action, params, timeout_s=30.0):
        params = params or {}
        if action == "auto_state":
            return _auto_state()
        if action == "auto_mark":
            return _auto_mark(params)
        return _post_json(base + "/reports/daily/digest-gateway",
                          {"action": action, "params": params},
                          timeout_s=float(timeout_s) + 15.0)

    return PluginContext(
        plugin_id="group-daily", config=config, data_dir=data_dir, kv=kv,
        services={"digest_gateway": gateway},
        logger=lambda m: print(
            "[fmbot-group-daily] " + m.removeprefix("[plugin:group-daily] "),
            flush=True))
