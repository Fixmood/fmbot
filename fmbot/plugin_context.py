"""宿主侧插件上下文注入：把 FM 本体既有数据/服务接到插件上，数据无损。

QQ 与 Matrix 两个适配层共用同一个 PluginHost（挂在 react 上），
插件只加载一份、状态不分裂；定时任务也只由一处调度。
"""
from __future__ import annotations

from urllib.parse import urlencode

from . import chat_commands
from .chat_commands import repeat_text
from .media_bridge import archive_image, read_archived_image
from .plugin_api import PluginContext
from .plugin_loader import PluginHost


def _repeat_services(cfg, store):
    def repeat_check(room, group, sender, text):
        chat = room[len("mx_room_"):] if room.startswith("mx_room_") else group
        return repeat_text(cfg, store, room, chat, sender, text)

    def repeat_state(room, group, arg):
        chat = room[len("mx_room_"):] if room.startswith("mx_room_") else group
        chat = cfg.matrix_qq_bridges.get(chat, chat)
        url = cfg.domain_url.rstrip("/") + "/repeat-follow/state"
        payload = {"group_id": chat, "enabled": arg is True}
        state = chat_commands._http_json(url if arg != "" else url + "?" + urlencode({"group_id": chat}),
                           payload if arg != "" else None, timeout_s=4)
        return bool(state.get("enabled"))

    return {"repeat_check": repeat_check, "repeat_state": repeat_state}


def make_context_factory(cfg, react):
    store = react.store

    class _KV:
        def get(self, key, default=""):
            return store.get_kv(key, default)

        def set(self, key, value):
            store.set_kv(key, value)

    def factory(plugin_id, manifest, config, data_dir):
        if plugin_id == "saved-image":
            class _Gallery:
                def list(self, keyword):
                    return [row["media_ref"] for row in store.saved_images(keyword)]

                def add(self, keyword, ref, sha256, room="", sender="", message_id=""):
                    return store.add_saved_image(keyword, ref, sha256, room, sender, message_id)

                def read(self, ref):
                    return read_archived_image(cfg, ref)

                def put_bytes(self, data):
                    import hashlib
                    return archive_image(cfg, data), hashlib.sha256(data).hexdigest()

            return PluginContext(plugin_id=plugin_id, config=config, data_dir=data_dir,
                                 kv=_KV(), gallery=_Gallery())
        if plugin_id == "card-like":
            config = {**config, "owner_label": "Fix哥"}
            return PluginContext(
                plugin_id=plugin_id, config=config, data_dir=data_dir, kv=_KV(),
                logger=lambda m: print("[fmbot-onebot] " + m.removeprefix("[plugin:card-like] "), flush=True))
        if plugin_id == "repeat-follow":
            return PluginContext(plugin_id=plugin_id, config=config, data_dir=data_dir,
                                 kv=_KV(), services=_repeat_services(cfg, store))
        if plugin_id == "recall":
            return PluginContext(plugin_id=plugin_id, config=config, data_dir=data_dir, kv=_KV())
        if plugin_id == "qzone":
            from .qzone_host import qzone_context
            return qzone_context(cfg, config, data_dir, _KV())
        if plugin_id == "bili-scroll":
            from .bili_host import bili_context
            return bili_context(cfg, config, data_dir, _KV())
        if plugin_id == "dream-diary":
            from .dream_host import dream_context
            return dream_context(cfg, react, config, data_dir, _KV())
        if plugin_id == "group-daily":
            from .group_daily_host import group_daily_context
            return group_daily_context(cfg, config, data_dir, _KV())
        return None

    return factory


def shared_plugin_host(cfg, react) -> PluginHost:
    host = getattr(react, "_plugin_host", None)
    if host is None:
        host = PluginHost(context_factory=make_context_factory(cfg, react))
        react._plugin_host = host
    return host
