"""B站巡航插件的 FM 宿主注入：网关走桥端原始动作，模型走核心 agy 链，
数据目录指回既有 /opt/fm-bili-bridge（config/history/profile/bangumi/
weekly 无损；dream.json 归做梦日记插件，本插件不碰）。

B站账号 cookie/CSRF、QQ 发送凭据都留在桥端，插件只拿能力。
"""
from __future__ import annotations

import base64
import json
import os
import re
import urllib.request
from pathlib import Path

from .plugin_api import PluginContext

_BILI_DIR = Path(os.environ.get("FM_BILI_DIR", "/opt/fm-bili-bridge"))
_QZONE_DIR = Path(os.environ.get("FM_QZONE_DIR", "/opt/fm-agy-bridge/qzone"))


def _post_json(url: str, payload: dict, timeout_s: float) -> dict:
    req = urllib.request.Request(
        url, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"}, method="POST")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=timeout_s) as resp:
        data = json.loads(resp.read().decode("utf-8", "ignore") or "{}")
    return data if isinstance(data, dict) else {}


def bili_context(cfg, config, data_dir, kv) -> PluginContext:
    bridge = str(getattr(cfg, "bili_url", "http://172.20.0.1:18790")).rstrip("/")
    agy = str(getattr(cfg, "agy_url", "http://172.20.0.1:18788")).rstrip("/")
    config = {**config, "persona_label": "FM"}

    def gateway(action, params, timeout_s=22.0):
        try:
            return _post_json(bridge + "/bili/gateway",
                              {"action": action, "params": params or {},
                               "timeout_s": float(timeout_s)},
                              timeout_s=float(timeout_s) + 15.0)
        except Exception as exc:
            return {"ok": False, "error": "gateway_unreachable",
                    "message": f"bili gateway unreachable: {exc}"}

    def model_text(system, user, timeout_s=28.0, cover_b64=""):
        content = [{"type": "text", "text": user}]
        if cover_b64:
            content.append({"type": "image_url",
                            "image_url": {"url": f"data:image/jpeg;base64,{cover_b64}"}})
        payload = {
            "model": "gemini-4-hydrogen-low",
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": content if cover_b64 else user},
            ],
        }
        try:
            res = _post_json(agy + "/v1/chat/completions", payload,
                             timeout_s=float(timeout_s))
        except Exception as exc:
            print(f"[fmbot-bili] model err: {exc}", flush=True)
            return ""
        return str((((res.get("choices") or [{}])[0].get("message") or {})
                    .get("content")) or "").strip()


    def copy_chat(prompt, timeout_s=60.0, agy=False):
        """文案通道：apifuli gpt-6.3-astra 优先（桥端 /qzone/copy-chat），agy=True 走核心链。"""
        res = _post_json(str(getattr(cfg, "agy_url", "http://172.20.0.1:18788")).rstrip("/") + "/qzone/copy-chat",
                         {"prompt": prompt, "timeout_s": float(timeout_s),
                          "agy": bool(agy)},
                         timeout_s=240.0 if agy else float(timeout_s) + 15.0)
        if not res.get("ok"):
            raise RuntimeError(str(res.get("error") or "copy-chat failed"))
        return str(res.get("text") or "")

    def qzone_posts(limit=30):
        """最近 QQ 空间说说（只读 history），供动态同步去重/排队。"""
        try:
            hist = json.loads((_QZONE_DIR / "history.json").read_text(encoding="utf-8"))
        except Exception:
            return []
        out = []
        for e in hist[:max(1, int(limit or 30))] if isinstance(hist, list) else []:
            if not isinstance(e, dict):
                continue
            out.append({k: e.get(k) for k in (
                "tid", "content", "has_image", "image_file", "ugc_right",
                "source", "slot", "created_at", "time_str")})
        return out

    def qzone_image(image_file):
        """说说配图字节（b64），文件名只取 basename 防穿越。"""
        name = Path(str(image_file or "")).name
        if not name or not re.fullmatch(r"[A-Za-z0-9_.-]+", name):
            return {}
        f = _QZONE_DIR / "imgs" / name
        try:
            raw = f.read_bytes()
        except Exception:
            return {}
        if len(raw) < 400:
            return {}
        ext = name.rsplit(".", 1)[-1].lower() if "." in name else "jpg"
        return {"b64": base64.b64encode(raw).decode("ascii"), "ext": ext}

    def daily_outfit():
        """当日穿搭单一来源：与 QQ 空间共用 daily_outfit.json。
        空间先抽则读它的；文件过期则按日期稳定种子抽一套并落盘，
        空间之后读同一套——同日全平台白天同一套，睡前睡衣另算。"""
        import hashlib
        import time as _time
        today = _time.strftime("%Y-%m-%d", _time.gmtime(_time.time() + 8 * 3600))
        f = _QZONE_DIR / "daily_outfit.json"
        try:
            saved = json.loads(f.read_text(encoding="utf-8", errors="ignore"))
            if isinstance(saved, dict) and str(saved.get("date") or "") == today \
                    and str(saved.get("outfit") or "").strip():
                return str(saved["outfit"]).strip()
        except Exception:
            pass
        month = _time.gmtime(_time.time() + 8 * 3600).tm_mon
        if month in (11, 12, 1, 2, 3):
            pool = [
                "a relaxed charcoal wool coat over a cream knit sweater, blue jeans and white sneakers",
                "an oatmeal ribbed cardigan over a crisp white tee, dark trousers and sneakers",
                "a cropped vintage coffee-brown corduroy jacket over a soft gray hoodie and casual jeans",
                "a dark navy duffle jacket with a light gray knit scarf, dark jeans and sneakers",
                "a soft cream sherpa fleece pullover with subtle silver necklace, loose blue denim and sneakers",
                "a sage-green casual trench jacket over a white long-sleeve knit top and blue jeans",
            ]
        else:
            pool = [
                "a breezy sky-blue cotton button-up shirt over a white camisole and light denim",
                "a soft lavender cropped knit cardigan with light-wash denim jeans and sneakers",
                "a relaxed striped long-sleeve tee with casual trousers and a canvas crossbody bag",
                "a crisp cream linen blouse and light khaki casual pants",
            ]
        chosen = pool[int(hashlib.md5(today.encode()).hexdigest(), 16) % len(pool)]
        try:
            f.parent.mkdir(parents=True, exist_ok=True)
            tmp = f.with_suffix(".tmp")
            tmp.write_text(json.dumps({"date": today, "outfit": chosen},
                                      ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(f)
        except Exception:
            pass
        return chosen

    def draw_image(prompt, persona=False):
        """配图生图：与 QQ 空间说说同一条通道（桥端 /qzone/draw，Codex 主备）。"""
        try:
            res = _post_json(agy + "/qzone/draw",
                             {"prompt": prompt, "persona": bool(persona)},
                             timeout_s=240.0)
        except Exception as exc:
            return f"draw unreachable: {exc}", ""
        return str(res.get("error") or ""), str(res.get("image_url") or "")

    def resolve_image(ref):
        res = _post_json(agy + "/qzone/resolve-image", {"ref": ref or ""},
                         timeout_s=40.0)
        b64 = str(res.get("b64") or "")
        if not b64:
            return None, ""
        return base64.b64decode(b64), str(res.get("ext") or "jpg")

    return PluginContext(
        plugin_id="bili-scroll", config=config, data_dir=_BILI_DIR, kv=kv,
        services={"bili_gateway": gateway, "model_text": model_text,
                  "copy_chat": copy_chat, "draw_image": draw_image,
                  "resolve_image": resolve_image,
                  "qzone_posts": qzone_posts, "qzone_image": qzone_image,
                  "daily_outfit": daily_outfit},
        logger=lambda m: print("[fmbot-bili] " + m.removeprefix("[plugin:bili-scroll] "),
                               flush=True))
