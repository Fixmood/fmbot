"""Small, conversation-scoped buffers for inbound turns."""
from __future__ import annotations

import asyncio
import re
import time
from collections import OrderedDict


class ChatIngress:
    def __init__(self):
        self._pending = {}
        self._images = OrderedDict()
        self._active = set()

    _REFERENTIAL = re.compile(
        r"什么时候|怎么回事|为什么|这张|这个|那个|刚才|上面|图里|图片|它呢|呢[？?]?$|啥时候|何时")

    def images(self, room, sender, current, *, followup, text=""):
        key = (room, sender)
        now = time.monotonic()
        if current:
            self._images[key] = (now + 120, list(current[:4]))
            self._images.move_to_end(key)
            if len(self._images) > 256:
                self._images.popitem(last=False)
            return current
        entry = self._images.get(key)
        want = followup or bool(self._REFERENTIAL.search(text or ""))
        return list(entry[1]) if want and entry and now <= entry[0] else []

    def pending(self, room, sender):
        return (room, sender) in self._active

    async def merge(self, room, sender, text, images, *, wait=0.30):
        key = (asyncio.get_running_loop(), room, sender)
        batch = self._pending.get(key)
        if batch is not None and len(batch) < 12:
            batch.append((text, list(images)))
            return None
        if batch is not None:
            await asyncio.sleep(wait)
            return text, images
        batch = [(text, list(images))]
        self._pending[key] = batch
        self._active.add((room, sender))
        try:
            await asyncio.sleep(wait)
            return "\n".join(t for t, _ in batch if t), list(dict.fromkeys(i for _, refs in batch for i in refs))[:4]
        finally:
            self._pending.pop(key, None)
            self._active.discard((room, sender))
