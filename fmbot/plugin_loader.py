"""FM 插件加载器：扫 plugins/ 目录，读 plugin.yaml，加载 main.py 的 setup(ctx)。

宿主（onebot 等适配层）通过 PluginHost.route/execute 把事件交给插件。
宿主可为特定插件注入 kv/gallery（如 FM 本体把存图插件接到现有图库），
没注入时用插件数据目录下的默认 sqlite 实现，下载即用。
"""
from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import os
import sqlite3
import sys
import threading
from pathlib import Path

from .plugin_api import API_VERSION, MessageEvent, PluginContext, RouteResult


def _parse_simple_yaml(text: str) -> dict:
    """只解析插件清单需要的子集：顶层标量 + 一层嵌套 dict（config）。"""
    root: dict = {}
    current = None
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        indent = len(line) - len(line.lstrip())
        key, _, value = line.strip().partition(":")
        value = value.strip().strip("'\"")
        if indent == 0:
            if value == "":
                current = {}
                root[key.strip()] = current
            else:
                root[key.strip()] = _scalar(value)
                current = None
        elif current is not None:
            current[key.strip()] = _scalar(value)
    return root


def _scalar(value: str):
    if value in ("true", "True"):
        return True
    if value in ("false", "False"):
        return False
    try:
        return int(value)
    except ValueError:
        pass
    try:
        return float(value)
    except ValueError:
        return value


class SqliteKV:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._lock = threading.Lock()
        with self._lock, self._conn:
            self._conn.execute("CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT)")

    def get(self, key: str, default: str = "") -> str:
        with self._lock:
            row = self._conn.execute("SELECT v FROM kv WHERE k=?", (key,)).fetchone()
        return row[0] if row else default

    def set(self, key: str, value: str) -> None:
        with self._lock, self._conn:
            self._conn.execute("INSERT OR REPLACE INTO kv VALUES (?,?)", (key, str(value)))


class FileGallery:
    """默认图片库：图片文件 + sqlite 索引，放在插件数据目录。"""

    def __init__(self, data_dir: Path):
        self.dir = Path(data_dir)
        self.files = self.dir / "images"
        self.files.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.dir / "gallery.db", check_same_thread=False)
        self._lock = threading.Lock()
        with self._lock, self._conn:
            self._conn.execute(
                "CREATE TABLE IF NOT EXISTS saved_images (keyword TEXT, ref TEXT, sha256 TEXT,"
                " room TEXT, sender TEXT, message_id TEXT, UNIQUE(keyword, sha256))")

    def put_bytes(self, data: bytes) -> tuple[str, str]:
        sha = hashlib.sha256(data).hexdigest()
        ref = f"file:{sha}"
        path = self.files / sha
        if not path.exists():
            path.write_bytes(data)
        return ref, sha

    def add(self, keyword, ref, sha256, room="", sender="", message_id="") -> bool:
        with self._lock, self._conn:
            cur = self._conn.execute(
                "INSERT OR IGNORE INTO saved_images VALUES (?,?,?,?,?,?)",
                (keyword, ref, sha256, room, sender, message_id))
            return cur.rowcount > 0

    def list(self, keyword) -> list:
        with self._lock:
            rows = self._conn.execute(
                "SELECT ref FROM saved_images WHERE keyword=?", (keyword,)).fetchall()
        return [r[0] for r in rows]

    def read(self, ref) -> bytes:
        if ref.startswith("file:"):
            path = self.files / ref[5:]
            return path.read_bytes() if path.exists() else b""
        return b""


class PluginHost:
    """加载并调度插件。context_factory(plugin_id, manifest, data_dir) -> PluginContext，
    宿主可借此注入自有 kv/gallery；返回 None 则用默认实现。"""

    def __init__(self, plugins_dir: Path | None = None, data_root: Path | None = None,
                 context_factory=None):
        base = Path(__file__).resolve().parent.parent
        self.plugins_dir = Path(os.environ.get("FM_PLUGINS_DIR") or plugins_dir or base / "plugins")
        self.data_root = Path(os.environ.get("FM_PLUGIN_DATA") or data_root or base / "data" / "plugins")
        self.context_factory = context_factory
        self.plugins: dict[str, object] = {}
        self.manifests: dict[str, dict] = {}
        self.load_all()

    def load_all(self) -> None:
        if not self.plugins_dir.is_dir():
            return
        for entry in sorted(self.plugins_dir.iterdir()):
            manifest_file = entry / "plugin.yaml"
            main_file = entry / "main.py"
            if not (entry.is_dir() and manifest_file.exists() and main_file.exists()):
                continue
            try:
                self._load(entry, manifest_file, main_file)
            except Exception as exc:  # 单个插件坏了不能拖死核心
                print(f"[fmbot-plugins] load {entry.name} failed: {type(exc).__name__}: {exc}", flush=True)

    def _load(self, entry: Path, manifest_file: Path, main_file: Path) -> None:
        manifest = _parse_simple_yaml(manifest_file.read_text(encoding="utf-8"))
        plugin_id = str(manifest.get("id") or entry.name)
        if int(manifest.get("api_version") or 1) > API_VERSION:
            raise ValueError(f"api_version {manifest.get('api_version')} > core {API_VERSION}")
        config = dict(manifest.get("config") or {})
        override = entry / "config.yaml"
        if override.exists():
            config.update(_parse_simple_yaml(override.read_text(encoding="utf-8")))
        data_dir = self.data_root / plugin_id
        data_dir.mkdir(parents=True, exist_ok=True)
        ctx = None
        if self.context_factory:
            ctx = self.context_factory(plugin_id, manifest, config, data_dir)
        if ctx is None:
            ctx = PluginContext(plugin_id=plugin_id, config=config, data_dir=data_dir,
                                kv=SqliteKV(data_dir / "kv.db"), gallery=FileGallery(data_dir))
        spec = importlib.util.spec_from_file_location(f"fm_plugin_{plugin_id.replace('-', '_')}", main_file)
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        plugin = module.setup(ctx)
        self.plugins[plugin_id] = plugin
        self.manifests[plugin_id] = manifest
        print(f"[fmbot-plugins] loaded {plugin_id} v{manifest.get('version', '?')}", flush=True)

    def route(self, event: MessageEvent, stage: str = "late", only=None) -> tuple[str, RouteResult] | None:
        """依次问插件。stage: early（开关类，先于其它指令）/ late（普通指令）。
        返回 (plugin_id, result)；result.action 为 pass 时返回 None。"""
        for plugin_id, plugin in self.plugins.items():
            if only is not None and plugin_id not in only:
                continue
            route = getattr(plugin, "route", None)
            if route is None:
                continue
            try:
                result = route(event, stage)
            except TypeError:
                result = route(event)
            if result is not None and result.action != "pass":
                return plugin_id, result
        return None

    async def execute(self, plugin_id: str, event: MessageEvent, payload):
        """返回插件 execute 的结果；observe 阶段返回 False 表示没处理，
        核心应继续原有逻辑，其余阶段返回值忽略。"""
        plugin = self.plugins.get(plugin_id)
        if plugin is not None:
            return await plugin.execute(event, payload)
        return None

    def scheduled_plugins(self):
        """声明了 on_schedule 的插件：[(plugin_id, plugin)]，核心定时调。"""
        return [(pid, p) for pid, p in self.plugins.items()
                if callable(getattr(p, "on_schedule", None))]


async def run_plugin_scheduler(host: PluginHost, interval_s: int = 60) -> None:
    """核心调度器：每分钟调声明了 on_schedule 的插件（做梦日记等）。
    单个插件出错不拖死调度；插件自己负责幂等/退避。"""
    async def _run_one(plugin_id, plugin):
        try:
            result = plugin.on_schedule()
            if asyncio.iscoroutine(result):
                await asyncio.wait_for(result, timeout=900)
        except Exception as exc:
            print(f"[fmbot-plugins] schedule {plugin_id} err: {type(exc).__name__}: {exc}", flush=True)

    while True:
        await asyncio.sleep(max(10, int(interval_s)))
        # 并发跑各插件：单个慢插件（如生图/巡航）不能堵住群日报 23:59 窗口
        await asyncio.gather(*(_run_one(pid, p) for pid, p in host.scheduled_plugins()))
