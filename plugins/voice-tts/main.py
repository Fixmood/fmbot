"""语音合成插件（纯规则不走模型）。

「fm 语音 <文本>」/「fm语音 <文本>」/ @机器人「语音 <文本>」
用 Edge TTS 合成 mp3，经核心 event.send_record 作为 QQ 语音条发出
（协议端 SnowLuma 自带 ffmpeg 转 silk）。群聊私聊均可用；
@别人没 @机器人时不抢指令。文本上限与限频见 plugin.yaml。
"""
from __future__ import annotations

import re
import time

try:
    from fmbot.plugin_api import RouteResult
except ImportError:
    class RouteResult:  # noqa: D101
        def __init__(self, action="pass", payload=None):
            self.action = action
            self.payload = payload


def parse_voice_command(text: str, bot_name: str = "fm"):
    """返回要合成的文本；空串表示只喊了指令没给文本；None 表示不是指令。"""
    s = re.sub(r"\[CQ:[^\]]+\]", "", text or "").strip()
    m = re.match(rf"^@?{re.escape(bot_name)}(?:bot)?[\s,，:：]*语音(?:[\s:：]+(.*))?$",
                 s, flags=re.IGNORECASE | re.DOTALL)
    if not m:
        # @机器人后 command_text 已去掉 @ 段，文本以「语音」开头也认，
        # 但要求后面有空格/冒号分隔，避免「语音识别怎么做」这类闲聊误触。
        m = re.match(r"^语音[\s:：]+(.+)$", s, flags=re.DOTALL)
        if not m:
            return None
        return m.group(1).strip()
    return (m.group(1) or "").strip()


async def synthesize_edge_tts(text: str, voice: str) -> bytes:
    import edge_tts

    chunks = []
    communicate = edge_tts.Communicate(text, voice)
    async for chunk in communicate.stream():
        if chunk.get("type") == "audio" and chunk.get("data"):
            chunks.append(chunk["data"])
    raw = b"".join(chunks)
    if not raw:
        raise RuntimeError("edge-tts returned no audio")
    return raw


class VoiceTtsPlugin:
    def __init__(self, ctx):
        self.ctx = ctx
        cfg = ctx.config or {}
        self.bot_name = str(cfg.get("bot_name", "fm"))
        self.voice = str(cfg.get("voice", "zh-CN-XiaoyiNeural"))
        self.max_len = int(cfg.get("max_len", 200))
        self.sender_cooldown = float(cfg.get("sender_cooldown_seconds", 20))
        self.room_cooldown = float(cfg.get("room_cooldown_seconds", 10))
        self._sender_at: dict[str, float] = {}
        self._room_at: dict[str, float] = {}

    def route(self, event, stage="late"):
        if stage != "late" or event.at_others_only:
            return RouteResult("pass")
        text = parse_voice_command(event.text, self.bot_name)
        if text is None:
            return RouteResult("pass")
        return RouteResult("handled", {"text": text})

    async def execute(self, event, payload):
        text = str((payload or {}).get("text") or "").strip()
        if not text:
            await event.send_text("用法：fm 语音 <要说的话>，比如 fm 语音 老大晚上好")
            return True
        if len(text) > self.max_len:
            await event.send_text(f"太长啦，语音最多 {self.max_len} 字，你这条 {len(text)} 字，拆短点再发。")
            return True
        now = time.time()
        if not event.is_owner:
            wait_s = self.sender_cooldown - (now - self._sender_at.get(event.sender, 0.0))
            wait_r = self.room_cooldown - (now - self._room_at.get(event.room, 0.0))
            wait = max(wait_s, wait_r)
            if wait > 0:
                await event.send_text(f"语音发太密啦，{int(wait) + 1} 秒后再来。")
                return True
        self._sender_at[event.sender] = now
        self._room_at[event.room] = now
        if event.send_record is None:
            await event.send_text("这个平台还不支持发语音条。")
            return True
        try:
            raw = await synthesize_edge_tts(text, self.voice)
        except Exception as exc:
            self.ctx.log(f"voice-tts synth failed: {exc}")
            await event.send_text("语音合成失败了，稍后再试一次。")
            return True
        try:
            await event.send_record(raw)
        except Exception as exc:
            self.ctx.log(f"voice-tts send failed: {exc}")
            await event.send_text("语音合成好了但没发出去，稍后再试。")
            return True
        return True


def setup(ctx):
    return VoiceTtsPlugin(ctx)
