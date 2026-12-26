"""Entrypoint starting FMBot HTTP API, Autonomy Loop, OneBot WS, and Matrix Client."""
from __future__ import annotations

import asyncio
import os
import threading
import time
from pathlib import Path

from .autonomy import AutonomyEngine
from .chat_background import ChatBackground
from .config import CUSTOM_SKILLS_DIR, DATA_DIR, WORKSPACE_DIR, load_runtime
from .hot_reload import HandlerReloader
from .llm import LLMRouter
from .matrix import MatrixClient
from .onebot import OneBotClient
from .plugin_loader import run_plugin_scheduler
from .persona import HumanlikeManager
from .react import ReactEngine
from .server import create_http_server
from .skill_forge import SkillForge
from .store import StateStore
from .tools import ToolRegistry


def _autonomy_worker(autonomy: AutonomyEngine, interval_s: int) -> None:
    time.sleep(15.0)
    while True:
        try:
            autonomy.tick(force=False)
        except Exception as exc:
            print(f"[fmbot-autonomy] tick error: {exc}", flush=True)
        time.sleep(max(60, int(interval_s)))


async def _run_drivers(ob: OneBotClient, mx: MatrixClient, cfg) -> None:
    tasks = []
    if cfg.onebot_enabled:
        tasks.append(asyncio.create_task(ob.run_forever()))
    if cfg.matrix_enabled:
        tasks.append(asyncio.create_task(mx.run_forever()))
    if tasks:
        background = ChatBackground(ob, mx, cfg)
        tasks.append(asyncio.create_task(run_plugin_scheduler(ob.plugins)))
        tasks.extend((
            asyncio.create_task(background.run(background.sync_controls, 30)),
            asyncio.create_task(background.run(background.deliver_due, 20)),
            asyncio.create_task(background.run(background.proactive_tick, 300)),
        ))
        await asyncio.gather(*tasks)
    else:
        while True:
            await asyncio.sleep(3600)


def main() -> None:
    cfg, vault = load_runtime()
    store = StateStore(DATA_DIR / "fmbot.db", Path(cfg.legacy_db_path) if cfg.legacy_db_path else None)
    forge = SkillForge(CUSTOM_SKILLS_DIR, WORKSPACE_DIR)
    hl = HumanlikeManager(cfg)
    llm = LLMRouter(cfg, vault, store)
    tools = ToolRegistry(cfg, vault, store, forge, humanlike=hl)
    react = ReactEngine(cfg, vault, store, llm, tools, humanlike=hl)
    ob = OneBotClient(cfg, vault, react)
    onebot_handlers = ob
    registry = tools
    reloader = None
    reload_stop = threading.Event()
    if os.environ.get("FMBOT_HOT_RELOAD") == "1":
        reloader = HandlerReloader(Path(__file__).resolve().parent, tools=tools, react=react, onebot=ob)
        tools, react, onebot_handlers = react.tools, ob.react, ob._event_handlers
    mx = MatrixClient(cfg, vault, react, onebot=onebot_handlers)
    ob.matrix = mx
    registry.ws_action = onebot_handlers.send_action_sync
    registry.mx_client = mx
    autonomy = AutonomyEngine(cfg, store, react, notify_cb=onebot_handlers.notify_owner if cfg.onebot_enabled else None)

    httpd = create_http_server(cfg, vault, store, tools, react, autonomy, plugin_host=ob.plugins)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    threading.Thread(target=_autonomy_worker, args=(autonomy, cfg.autonomy_interval_sec), daemon=True).start()
    if reloader is not None:
        threading.Thread(target=reloader.watch, args=(reload_stop,), name="fmbot-reload", daemon=True).start()
        print("[fmbot-reload] watching tools.py, react.py and onebot.py", flush=True)
    print(f"FMBot listening on http://{cfg.host}:{cfg.port} (onebot_enabled={cfg.onebot_enabled}, matrix_enabled={cfg.matrix_enabled})", flush=True)
    try:
        asyncio.run(_run_drivers(ob, mx, cfg))
    finally:
        reload_stop.set()


if __name__ == "__main__":
    main()
