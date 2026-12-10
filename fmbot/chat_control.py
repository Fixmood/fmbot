"""Cached domain policy and deterministic legacy chat plugins."""
from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlencode

from .scoped_memory import legacy_bridge_qq_id
from .tools import _http_json
from .media_bridge import fetch_bytes


def refresh_chat_controls(cfg, store):
    base = cfg.domain_url.rstrip("/")
    groups = {gid: [f"qq_group_{gid}"] for gid in cfg.active_groups}
    for room, gid in cfg.matrix_qq_bridges.items():
        if room in cfg.matrix_active_rooms:
            groups.setdefault(gid, []).append(f"mx_room_{room}")

    def query(path, **params):
        try:
            return _http_json(base + path + ("?" + urlencode(params) if params else ""), timeout_s=2)
        except (OSError, ValueError):
            return {}

    guard = query("/bot-guard/state")
    if isinstance(guard.get("accounts"), dict):
        store.set_kv("bot_guard_accounts", json.dumps(list(guard["accounts"]) if guard.get("enabled") else []))
    for gid, rooms in groups.items():
        online = query("/group-state", group_id=gid)
        repeat = query("/repeat-follow/state", group_id=gid)
        features = query("/group-capability", group_id=gid).get("capabilities", {})
        for room in rooms:
            if online.get("updated_at") is not None and isinstance(online.get("online"), bool):
                store.set_kv(f"online:{room}", str(int(online["online"])))
            if isinstance(repeat.get("enabled"), bool):
                store.set_kv(f"repeat:{room}", str(int(repeat["enabled"] and repeat.get("global_enabled", True))))
            for name, enabled in features.items():
                if isinstance(enabled, bool):
                    store.set_kv(f"capability:{room}:{name}", str(int(enabled)))
            if isinstance(features.get("agent"), bool):
                store.set_kv(f"agent:{room}", str(int(features["agent"])))


def guarded_bot(store, sender, *, matrix=False):
    if matrix:
        sender = legacy_bridge_qq_id(sender)
    return bool(sender and sender in json.loads(store.get_kv("bot_guard_accounts", "[]")))


def deletion_match(cfg, text):
    patterns = [rule for rule in cfg.inbound_delete_patterns if isinstance(rule, str) and 0 < len(rule) <= 256][:32]
    if not patterns or not text:
        return False
    # Old rules were POSIX extended regexes. Keep the matcher outside the driver process.
    args = ["grep", "-Eq"] + [arg for pattern in patterns for arg in ("-e", pattern)]
    try:
        return subprocess.run(args, input=text[:1000], text=True, capture_output=True, timeout=0.3).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def fix_codes(text):
    match = re.fullmatch(r"\*fix(?:\s+(.+))?", text.strip())
    return (match[1] or "").strip() if match else None


def decode_huma(cfg, codes, owner):
    if not owner:
        return "这条现在只对主人开放。"
    if not codes:
        return "用法：*fix <虎码编码>"
    if len(codes) > 2000:
        return "编码过长，请分段查询。"
    script = Path(cfg.huma_decode_script)
    if not script.is_file():
        return "虎码解码器未配置。"
    try:
        result = subprocess.run([sys.executable, str(script), codes], cwd=script.parent,
                                capture_output=True, text=True, errors="replace", timeout=10)
    except subprocess.TimeoutExpired:
        return "虎码解码超时，请稍后再试。"
    except OSError:
        return "虎码解码器无法启动。"
    return (result.stdout.strip()[:2000] or "解码器没有输出。") if result.returncode == 0 else "虎码解码失败。"


def huma_annotation(cfg, text: str) -> tuple[bytes, str]:
    base = cfg.domain_url.rstrip("/")
    result = _http_json(base + "/huma/annotate-text", {"text": text.strip()[:800]}, timeout_s=8)
    key = str(result.get("id") or "")
    if not re.fullmatch(r"[0-9a-f]{16}", key):
        return b"", ""
    return fetch_bytes(base + "/huma/annotate.png?" + urlencode({"id": key, "v": "fmbot"}), timeout_s=12)
