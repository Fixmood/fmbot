"""Direct OneBot v11 WebSocket driver + transparent split-proxy for zero-downtime cosmobot handoff."""
from __future__ import annotations

import asyncio
import json
import re
import uuid

import websockets

from .config import BotConfig, CredentialVault
from .react import ReactEngine


def _format_onebot_msg(text: str) -> str:
    return re.sub(r"\[image\]\s*(https?://\S+|file://\S+)", r"[CQ:image,file=\1]", text or "").strip()


def _split_humanlike_chunks(text: str) -> list[str]:
    clean = _format_onebot_msg(text)
    if not clean:
        return []
    if "\n- " in clean or "```" in clean or len(clean) > 220:
        return [clean]
    parts = [p.strip() for p in re.split(r"\n{1,2}", clean) if p.strip()]
    return parts[:4] if parts else [clean]


class OneBotClient:
    def __init__(self, cfg: BotConfig, vault: CredentialVault, react: ReactEngine):
        self.cfg = cfg
        self.vault = vault
        self.react = react
        self._running = False
        self._ws = None
        self._pending: dict[str, asyncio.Future] = {}
        self._loop: asyncio.AbstractEventLoop | None = None

    async def send_action(self, action: str, params: dict, timeout_s: float = 15.0) -> dict:
        if self._ws is None:
            return {"status": "failed", "error": "OneBot WS not connected"}
        echo_id = f"fm_{uuid.uuid4().hex[:10]}"
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[echo_id] = fut
        try:
            payload = {"action": action, "params": params, "echo": echo_id}
            await self._ws.send(json.dumps(payload, ensure_ascii=False))
            return await asyncio.wait_for(fut, timeout=timeout_s)
        except Exception as exc:
            return {"status": "failed", "error": str(exc)}
        finally:
            self._pending.pop(echo_id, None)

    def notify_owner(self, text: str) -> None:
        if not self.cfg.owner_ids or not text or self._loop is None:
            return
        asyncio.run_coroutine_threadsafe(
            self.send_action("send_private_msg", {"user_id": int(self.cfg.owner_ids[0]), "message": _format_onebot_msg(text)[:1500]}),
            self._loop,
        )

    def is_claimed_event(self, evt: dict) -> bool:
        """Return True if this OneBot event is handled by FMBot (so legacy proxy hides it from cosmobot)."""
        if evt.get("post_type") != "message":
            return False
        uid = str(evt.get("user_id") or "")
        if uid and uid == str(self.cfg.bot_qq):
            return False
        mtype = evt.get("message_type")
        if mtype == "private":
            return uid in set(self.cfg.active_users)
        if mtype == "group":
            gid = str(evt.get("group_id") or "")
            return gid in set(self.cfg.active_groups)
        return False

    def _should_handle(self, evt: dict) -> tuple[bool, str, bool]:
        if not self.is_claimed_event(evt):
            return False, "", False
        uid = str(evt.get("user_id") or "")
        is_owner = uid in set(self.cfg.owner_ids)
        mtype = evt.get("message_type")
        raw_msg = str(evt.get("raw_message") or "")
        if not raw_msg and isinstance(evt.get("message"), list):
            raw_msg = "".join(
                str((seg.get("data") or {}).get("text") or "")
                for seg in evt["message"]
                if isinstance(seg, dict) and seg.get("type") == "text"
            )
        if mtype == "group":
            addressed = f"[CQ:at,qq={self.cfg.bot_qq}]" in raw_msg or raw_msg.lower().startswith(("fm ", "fm,", "@fm"))
            if not addressed:
                return False, "", False
            cleaned = re.sub(r"\[CQ:at,qq=\d+\]", "", raw_msg).strip()
            cleaned = re.sub(r"^(?:fm[,，:：\s]+)", "", cleaned, flags=re.IGNORECASE).strip()
            return True, cleaned, is_owner
        return True, raw_msg.strip(), is_owner

    async def _run_split_proxy(self) -> None:
        """Transparent WS proxy on proxy_port that filters out FMBot-claimed events before reaching legacy cosmobot."""
        if not self.cfg.proxy_enabled:
            return
        headers = {"Authorization": f"Bearer {self.vault.onebot_token}"} if self.vault.onebot_token else {}

        async def _handle_legacy(legacy_ws) -> None:
            print("[fmbot-proxy] legacy cosmobot attached to split proxy", flush=True)
            try:
                async with websockets.connect(
                    self.cfg.onebot_ws_url,
                    additional_headers=headers,
                    ping_interval=20,
                    max_size=64 * 1024 * 1024,
                ) as upstream:
                    async def _up_to_down() -> None:
                        async for msg in upstream:
                            if isinstance(msg, str):
                                try:
                                    evt = json.loads(msg)
                                    if isinstance(evt, dict) and self.is_claimed_event(evt):
                                        continue
                                except Exception:
                                    pass
                            await legacy_ws.send(msg)

                    async def _down_to_up() -> None:
                        async for msg in legacy_ws:
                            await upstream.send(msg)

                    t1 = asyncio.create_task(_up_to_down())
                    t2 = asyncio.create_task(_down_to_up())
                    done, pending = await asyncio.wait([t1, t2], return_when=asyncio.FIRST_COMPLETED)
                    for p in pending:
                        p.cancel()
            except Exception as exc:
                print(f"[fmbot-proxy] disconnected ({exc})", flush=True)

        srv = await websockets.serve(_handle_legacy, self.cfg.host, self.cfg.proxy_port, max_size=64 * 1024 * 1024)
        print(f"[fmbot-proxy] split proxy listening on ws://{self.cfg.host}:{self.cfg.proxy_port}/", flush=True)
        await srv.wait_closed()

    async def run_forever(self) -> None:
        if not self.cfg.onebot_enabled:
            return
        self._running = True
        self._loop = asyncio.get_running_loop()
        asyncio.create_task(self._run_split_proxy())
        headers = {"Authorization": f"Bearer {self.vault.onebot_token}"} if self.vault.onebot_token else {}
        while self._running:
            try:
                async with websockets.connect(
                    self.cfg.onebot_ws_url,
                    additional_headers=headers,
                    ping_interval=20,
                    max_size=64 * 1024 * 1024,
                ) as ws:
                    self._ws = ws
                    print(f"[fmbot-onebot] connected to {self.cfg.onebot_ws_url}", flush=True)
                    async for raw in ws:
                        try:
                            evt = json.loads(raw)
                        except Exception:
                            continue
                        if isinstance(evt, dict) and evt.get("echo") and evt["echo"] in self._pending:
                            fut = self._pending[evt["echo"]]
                            if not fut.done():
                                fut.set_result(evt)
                            continue
                        ok, text, is_owner = self._should_handle(evt)
                        if not ok or not text:
                            continue
                        asyncio.create_task(self._dispatch(evt, text, is_owner))
            except Exception as exc:
                self._ws = None
                print(f"[fmbot-onebot] reconnect in 5s ({exc})", flush=True)
                await asyncio.sleep(5)

    async def _dispatch(self, evt: dict, text: str, is_owner: bool) -> None:
        mtype = evt.get("message_type")
        uid = str(evt.get("user_id") or "")
        gid = str(evt.get("group_id") or "")
        conv_key = f"qq_group_{gid}" if mtype == "group" else f"qq_priv_{uid}"
        res = await asyncio.to_thread(
            self.react.run,
            text,
            conv_key,
            is_owner,
            "qq",
        )
        ans = str(res.get("answer") or "").strip()
        for chunk in _split_humanlike_chunks(ans):
            if mtype == "group":
                r = await self.send_action("send_group_msg", {"group_id": int(gid), "message": chunk})
            else:
                r = await self.send_action("send_private_msg", {"user_id": int(uid), "message": chunk})
            if r.get("status") != "ok":
                print(f"[fmbot-onebot] send error: {r}", flush=True)
            await asyncio.sleep(0.35)
