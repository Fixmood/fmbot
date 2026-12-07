"""Direct OneBot v11 WebSocket & HTTP driver replacing Haskell cosmobot driver.qq."""
from __future__ import annotations

import asyncio
import json
import re
from urllib.request import Request, urlopen

import websockets

from .config import BotConfig, CredentialVault
from .react import ReactEngine


def _format_onebot_msg(text: str) -> str:
    return re.sub(r"\[image\]\s*(https?://\S+|file://\S+)", r"[CQ:image,file=\1]", text or "").strip()


def _split_humanlike_chunks(text: str) -> list[str]:
    clean = _format_onebot_msg(text)
    if not clean:
        return []
    # Preserve multi-line markdown lists/code as single block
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

    def send_http(self, action: str, params: dict) -> dict:
        url = self.cfg.onebot_http_url.rstrip("/") + "/" + action.lstrip("/")
        hdrs = {"Content-Type": "application/json"}
        if self.vault.onebot_token:
            hdrs["Authorization"] = f"Bearer {self.vault.onebot_token}"
        req = Request(url, data=json.dumps(params, ensure_ascii=False).encode("utf-8"), headers=hdrs, method="POST")
        try:
            with urlopen(req, timeout=15.0) as resp:
                return json.loads(resp.read().decode("utf-8", errors="replace"))
        except Exception as exc:
            return {"status": "failed", "error": str(exc)}

    def notify_owner(self, text: str) -> None:
        if not self.cfg.owner_ids or not text:
            return
        self.send_http("send_private_msg", {"user_id": int(self.cfg.owner_ids[0]), "message": text[:1500]})

    def _should_handle(self, evt: dict) -> tuple[bool, str, bool]:
        if evt.get("post_type") != "message":
            return False, "", False
        uid = str(evt.get("user_id") or "")
        if uid and uid == str(self.cfg.bot_qq):
            return False, "", False
        is_owner = uid in set(self.cfg.owner_ids)
        mtype = evt.get("message_type")
        raw_msg = str(evt.get("raw_message") or "")
        # Strict canary isolation: only handle explicitly opted-in groups or private test users
        if mtype == "group":
            gid = str(evt.get("group_id") or "")
            if gid not in set(self.cfg.active_groups):
                return False, "", False
            addressed = f"[CQ:at,qq={self.cfg.bot_qq}]" in raw_msg or raw_msg.lower().startswith(("fm ", "fm,", "@fm"))
            if not addressed:
                return False, "", False
            cleaned = re.sub(r"\[CQ:at,qq=\d+\]", "", raw_msg).strip()
            cleaned = re.sub(r"^(?:fm[,，:：\s]+)", "", cleaned, flags=re.IGNORECASE).strip()
            return True, cleaned, is_owner
        if mtype == "private":
            if uid not in set(self.cfg.active_users):
                return False, "", False
            return True, raw_msg.strip(), is_owner
        return False, "", False

    async def run_forever(self) -> None:
        if not self.cfg.onebot_enabled:
            return
        self._running = True
        headers = {"Authorization": f"Bearer {self.vault.onebot_token}"} if self.vault.onebot_token else {}
        while self._running:
            try:
                async with websockets.connect(self.cfg.onebot_ws_url, additional_headers=headers, ping_interval=20) as ws:
                    print(f"[fmbot-onebot] connected to {self.cfg.onebot_ws_url}", flush=True)
                    async for raw in ws:
                        try:
                            evt = json.loads(raw)
                        except Exception:
                            continue
                        ok, text, is_owner = self._should_handle(evt)
                        if not ok or not text:
                            continue
                        asyncio.create_task(self._dispatch(evt, text, is_owner))
            except Exception as exc:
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
                self.send_http("send_group_msg", {"group_id": int(gid), "message": chunk})
            else:
                self.send_http("send_private_msg", {"user_id": int(uid), "message": chunk})
            await asyncio.sleep(0.4)
