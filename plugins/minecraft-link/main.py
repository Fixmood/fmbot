"""Minecraft 联动：主人 QQ 私聊 -> MC 桥接。严格识别，防误触发。"""
from __future__ import annotations

import asyncio
import json
import re
import urllib.request

try:
    from fmbot.plugin_api import RouteResult
except ImportError:
    class RouteResult:
        def __init__(self, action="pass", payload=None):
            self.action = action
            self.payload = payload

# 明确游戏语境才触发：游戏/MC/我的世界 + 动作，或固定问法
_GAME_CTX = re.compile(r"游戏里|MC里|mc里|我的世界|Minecraft|minecraft")
_GAME_ASK = re.compile(
    r"^(你在游戏里|游戏里你|你在MC里|MC里你).{0,10}(干什么|干嘛|怎么样|忙什么)")
_GAME_CMD = re.compile(
    r"(去游戏里|到游戏里|游戏里去|MC里去|去MC里).{0,30}"
    r"(收|砍|捡|盖|喂|交易|合成|种|挖|存|拿|把|帮|去)")


def is_mc_command(text: str) -> bool:
    t = (text or "").strip()
    if not t or len(t) > 120:
        return False
    if _GAME_ASK.search(t):
        return True
    if _GAME_CMD.search(t):
        return True
    # 「游戏里」+ 明确动作词，且不是闲聊感叹
    if _GAME_CTX.search(t) and re.search(
            r"收小麦|收菜|砍木头|砍树|捡东西|盖房子|喂.{0,3}(宠物|团子|旺财)|村民交易|"
            r"合成|种地|挖矿|存箱子|把.+给我|调到晚上|调到白天|和平模式|"
            r"大项目|MC日记|游戏日记", t):
        return True
    return False


class MinecraftLinkPlugin:
    def __init__(self, ctx):
        self.ctx = ctx
        cfg = ctx.config or {}
        self.bridge_url = str(cfg.get("bridge_url") or "http://127.0.0.1:18765")

    def route(self, event, stage="late"):
        if stage != "late":
            return RouteResult("pass")
        if getattr(event, "is_group", True):
            return RouteResult("pass")
        if not getattr(event, "is_owner", False):
            return RouteResult("pass")
        if getattr(event, "at_others_only", False):
            return RouteResult("pass")
        if is_mc_command(getattr(event, "text", "") or ""):
            return RouteResult("handled", {"text": event.text})
        return RouteResult("pass")

    def _call_bridge(self, text: str) -> str:
        req = urllib.request.Request(
            self.bridge_url.rstrip("/") + "/qq/command",
            data=json.dumps({"text": text}, ensure_ascii=False).encode(),
            method="POST", headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=180) as resp:
            body = json.loads(resp.read().decode(errors="replace"))
        return str(body.get("result") or body.get("reply") or "")

    async def execute(self, event, payload):
        text = (payload or {}).get("text") or event.text
        try:
            reply = await asyncio.to_thread(self._call_bridge, text)
        except Exception as e:
            reply = f"游戏那边没接上（{type(e).__name__}），等下再喊我。"
        if reply:
            await event.send_text(reply)
        return True


def setup(ctx):
    return MinecraftLinkPlugin(ctx)
