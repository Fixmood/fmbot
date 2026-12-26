"""QQ 空间插件的 FM 宿主注入：网关/文案/生图/取图走桥端核心能力，
数据目录指回既有 /opt/fm-agy-bridge/qzone（config/history/attempts/
interact_state/imgs 无损），生活素材读世界快照与 B站足迹。

账号、cookie、模型密钥、人物参考图都留在桥端，插件只拿能力。
"""
from __future__ import annotations

import base64
import json
import os
import urllib.request
from pathlib import Path

from .plugin_api import PluginContext

_QZONE_DIR = Path(os.environ.get("FM_QZONE_DIR", "/opt/fm-agy-bridge/qzone"))
_WORLD_STATE = Path(os.environ.get("FM_WORLD_STATE", "/opt/fm-world-bridge/state.json"))
_BILI_RECORDS = Path(os.environ.get(
    "FM_BILI_RECORDS", "/opt/fm-bili-bridge/history/records.json"))


def _post_json(url: str, payload: dict, timeout_s: float) -> dict:
    req = urllib.request.Request(
        url, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"}, method="POST")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=timeout_s) as resp:
        data = json.loads(resp.read().decode("utf-8", "ignore") or "{}")
    return data if isinstance(data, dict) else {}


def _load_json(path: Path, default):
    try:
        data = json.loads(path.read_text(encoding="utf-8", errors="ignore"))
        return data if isinstance(data, type(default)) else default
    except Exception:
        return default


def _life_context() -> dict:
    world = _load_json(_WORLD_STATE, {})
    titles = []
    recs = _load_json(_BILI_RECORDS, [])
    if isinstance(recs, list):
        titles = [str(r.get("title") or "") for r in recs[:5] if isinstance(r, dict)]
    return {"world": world, "bili_titles": titles}


def qzone_context(cfg, config, data_dir, kv) -> PluginContext:
    base = str(getattr(cfg, "agy_url", "http://172.20.0.1:18788")).rstrip("/")
    config = {**config,
              "persona_label": "FM（20岁左右女生）",
              "image_url_base": base + "/qzone/img/"}

    def gateway(action, params, timeout_s=22.0):
        try:
            return _post_json(base + "/qzone/gateway",
                              {"action": action, "params": params or {},
                               "timeout_s": float(timeout_s)},
                              timeout_s=float(timeout_s) + 15.0)
        except Exception as exc:
            return {"status": "failed", "message": f"qzone gateway unreachable: {exc}"}

    def copy_chat(prompt, timeout_s=45.0, agy=False):
        res = _post_json(base + "/qzone/copy-chat",
                         {"prompt": prompt, "timeout_s": float(timeout_s),
                          "agy": bool(agy)},
                         timeout_s=240.0 if agy else float(timeout_s) + 15.0)
        if not res.get("ok"):
            raise RuntimeError(str(res.get("error") or "copy-chat failed"))
        return str(res.get("text") or "")

    def draw_image(prompt, persona=False):
        try:
            res = _post_json(base + "/qzone/draw",
                             {"prompt": prompt, "persona": bool(persona)},
                             timeout_s=240.0)
        except Exception as exc:
            return f"draw unreachable: {exc}", ""
        return str(res.get("error") or ""), str(res.get("image_url") or "")

    def resolve_image(ref):
        res = _post_json(base + "/qzone/resolve-image", {"ref": ref or ""},
                         timeout_s=40.0)
        b64 = str(res.get("b64") or "")
        if not b64:
            return None, ""
        return base64.b64decode(b64), str(res.get("ext") or "jpg")

    return PluginContext(
        plugin_id="qzone", config=config, data_dir=_QZONE_DIR, kv=kv,
        services={"qzone_gateway": gateway, "copy_chat": copy_chat,
                  "draw_image": draw_image, "resolve_image": resolve_image,
                  "life_context": _life_context},
        logger=lambda m: print("[fmbot-qzone] " + m.removeprefix("[plugin:qzone] "),
                               flush=True))
