"""Entrypoint starting FMBot HTTP API, Autonomy Loop, and OneBot WS client + split proxy."""
from __future__ import annotations

import asyncio
import threading
import time

from .autonomy import AutonomyEngine
from .config import CUSTOM_SKILLS_DIR, DATA_DIR, WORKSPACE_DIR, load_runtime
from .llm import LLMRouter
from .onebot import OneBotClient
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


def main() -> None:
    cfg, vault = load_runtime()
    store = StateStore(DATA_DIR / "fmbot.db")
    forge = SkillForge(CUSTOM_SKILLS_DIR, WORKSPACE_DIR)
    hl = HumanlikeManager(cfg)
    llm = LLMRouter(cfg, vault)
    tools = ToolRegistry(cfg, vault, store, forge, humanlike=hl)
    react = ReactEngine(cfg, vault, store, llm, tools, humanlike=hl)
    ob = OneBotClient(cfg, vault, react)
    tools.ws_action = ob.send_action_sync
    autonomy = AutonomyEngine(cfg, store, react, notify_cb=ob.notify_owner if cfg.onebot_enabled else None)

    httpd = create_http_server(cfg, vault, store, tools, react, autonomy)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    threading.Thread(target=_autonomy_worker, args=(autonomy, cfg.autonomy_interval_sec), daemon=True).start()
    print(f"FMBot listening on http://{cfg.host}:{cfg.port} (onebot_enabled={cfg.onebot_enabled})", flush=True)

    if cfg.onebot_enabled:
        asyncio.run(ob.run_forever())
    else:
        while True:
            time.sleep(3600)


if __name__ == "__main__":
    main()
