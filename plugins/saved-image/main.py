"""存图插件（彼方格式，纯规则不走模型）。

存图：引用图片或同消息带图发「命名<关键词>」，或先发图后 2 分钟内命名。
取图：「<关键词>.jpg」随机回一张，「<关键词>.jpg*N」逐张回 N 张（上限可配）。
开关：群里发「开启存图/关闭存图/存图状态」，按群独立、默认开、群友可控；
关闭后本群存图/取图完全不响应（让给别的机器人），私聊不受影响。

依赖核心提供的 ctx.kv / ctx.gallery / event.send_text / event.send_image，
可选 event.collect_images（核心帮忙收集引用/最近图片）；没有时自行下载同消息图片。
"""
from __future__ import annotations

import asyncio
import random
import re
import time
import urllib.request

try:  # FM 核心里运行
    from fmbot.plugin_api import RouteResult
except ImportError:  # 独立分发时不依赖核心包
    class RouteResult:  # noqa: D101
        def __init__(self, action="pass", payload=None):
            self.action = action
            self.payload = payload

_KEYWORD_BAD = re.compile(r"[\s\[\]*/\\]|[\x00-\x1f\x7f]")
_SWITCH = {
    "存图开": True, "存图开启": True, "开启存图": True, "打开存图": True,
    "存图关": False, "存图关闭": False, "关闭存图": False, "关掉存图": False,
}


def valid_keyword(keyword: str, max_len: int = 30) -> bool:
    keyword = (keyword or "").strip()
    return bool(keyword and len(keyword) <= max_len
                and ".jpg" not in keyword.casefold() and not _KEYWORD_BAD.search(keyword))


def parse_command(text: str, max_len: int = 30):
    """返回 ("save", 关键词, 1) / ("fetch", 关键词, 张数) / ("invalid", "", 0) / None。"""
    s = (text or "").strip()
    if not s:
        return None
    if s.startswith("命名"):
        keyword = s[len("命名"):].strip()
        return ("save", keyword, 1) if valid_keyword(keyword, max_len) else ("invalid", "", 0)
    match = re.fullmatch(r"([^\s\[\]*/\\]+)\.jpg(?:\*(\d{1,3}))?", s, re.IGNORECASE)
    if match and valid_keyword(match.group(1), max_len):
        return "fetch", match.group(1), max(1, int(match.group(2)) if match.group(2) else 1)
    return None


def parse_switch(text: str, bot_name: str = "fm"):
    """返回 True/False/"status"/None。整句精确匹配，闲聊提到存图不会误触。"""
    compact = re.sub(r"\s+", "", text or "").casefold()
    if bot_name:
        compact = re.sub(rf"^@?{re.escape(bot_name.casefold())}[,，:：]?", "", compact)
    if compact in _SWITCH:
        return _SWITCH[compact]
    return "status" if compact == "存图状态" else None


class SavedImagePlugin:
    def __init__(self, ctx):
        self.ctx = ctx
        cfg = ctx.config or {}
        self.max_keyword = int(cfg.get("max_keyword_len", 30))
        self.max_fetch = int(cfg.get("max_fetch", 10))
        self.max_save = int(cfg.get("max_save_per_command", 4))
        self.bot_name = str(cfg.get("bot_name", "fm"))

    # ---- 开关状态（按群，存 ctx.kv） ----
    def enabled(self, room: str) -> bool:
        return self.ctx.kv.get(f"saved_image:{room}", "1") != "0"

    # ---- 路由：early 处理开关，late 处理存图/取图 ----
    def route(self, event, stage="late"):
        if event.at_others_only:
            return RouteResult("pass")
        if stage == "early":
            switch = parse_switch(event.text, self.bot_name)
            if switch is not None:
                return RouteResult("handled", ("switch", switch))
            return RouteResult("pass")
        command = parse_command(event.text, self.max_keyword)
        if command is None:
            return RouteResult("pass")
        if event.is_group and not self.enabled(event.room):
            return RouteResult("ignore")  # 本群已关闭：完全让给别人
        if command[0] == "fetch" and event.image_urls:
            return RouteResult("pass")    # 带图发 xxx.jpg 不是取图
        return RouteResult("handled", ("command", command))

    async def execute(self, event, payload):
        kind, data = payload
        if kind == "switch":
            await self._switch(event, data)
        else:
            await self._command(event, data)

    async def _switch(self, event, switch):
        if not event.is_group:
            message = "存图开关按群控制，在群里发「开启存图/关闭存图」即可；私聊存图不受影响。"
        else:
            enabled = self.enabled(event.room)
            if switch == "status":
                message = "本群存图当前已开启。" if enabled else "本群存图当前已关闭。"
            elif switch == enabled:
                message = "本群存图已经是开启状态。" if enabled else "本群存图已经是关闭状态。"
            else:
                self.ctx.kv.set(f"saved_image:{event.room}", "1" if switch else "0")
                message = "存图已开启。" if switch else "存图已关闭。"
                self.ctx.log(f"switch room={event.room} enabled={switch} by={event.sender}")
        await event.send_text(message)

    async def _command(self, event, command):
        action, keyword, count = command
        gallery = self.ctx.gallery
        if action == "invalid":
            await event.send_text(
                f"关键词要 1-{self.max_keyword} 字、不能带空格或 .jpg，如：命名猫猫")
            return
        if action == "fetch":
            refs = list(gallery.list(keyword))
            if not refs:
                await event.send_text("换个关键词逝世吧……")
                return
            random.shuffle(refs)
            wanted = min(count, self.max_fetch)
            sent = 0
            for ref in refs[:wanted]:
                raw = await asyncio.to_thread(gallery.read, ref)
                if not raw:
                    continue
                await event.send_image(raw)
                sent += 1
            if sent < wanted:
                await event.send_text("没了")
            elif count > self.max_fetch:
                await event.send_text(f"一次最多发 {self.max_fetch} 张哦")
            return
        # save
        started = time.monotonic()
        if event.collect_images is not None:
            collected = await event.collect_images()
        else:
            collected = await asyncio.to_thread(self._download_same_message, event)
        items = list(collected.get("items") or [])[: self.max_save]
        if not items and not collected.get("found"):
            await event.send_text("没找到要命名的图，先发图或引用图片再命名~")
            return
        inserted = duplicates = 0
        for ref, sha in items:
            if gallery.add(keyword, ref, sha, event.room, event.sender,
                           collected.get("source_message_id") or event.message_id):
                inserted += 1
            else:
                duplicates += 1
        if inserted:
            answer = f"已收 -> {keyword}"
        elif duplicates:
            answer = f"这张已经收过了 -> {keyword}"
        else:
            answer = "这张图没收成，换一张试试~"
        self.ctx.log(f"save keyword={keyword} source={collected.get('source')} "
                     f"items={len(items)} inserted={inserted} duplicates={duplicates} "
                     f"failed={collected.get('failed', 0)} "
                     f"elapsed_ms={int((time.monotonic() - started) * 1000)}")
        await event.send_text(answer)

    def _download_same_message(self, event) -> dict:
        items, failed = [], 0
        for url in list(event.image_urls)[: self.max_save]:
            try:
                req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
                with urllib.request.urlopen(req, timeout=8) as resp:
                    data = resp.read(8 * 1024 * 1024 + 1)
                if not data or len(data) > 8 * 1024 * 1024:
                    raise ValueError("bad image")
                items.append(self.ctx.gallery.put_bytes(data))
            except Exception:
                failed += 1
        return {"items": items, "source": "same-message",
                "source_message_id": event.message_id, "failed": failed,
                "found": bool(event.image_urls)}


def setup(ctx):
    return SavedImagePlugin(ctx)
