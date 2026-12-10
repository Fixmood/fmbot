"""Read-only adapters for Cosmobot's SQLite chat data."""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path

RECENT_THREAD_SECONDS = 30 * 60


def legacy_chat_keys(room: str) -> tuple[str, tuple[str, ...]] | None:
    if room.startswith(("qq_group_", "qq_priv_")):
        return "qq", (room.rsplit("_", 1)[-1],)
    if room.startswith("mx_room_"):
        key = 14695981039346656037
        for char in room.removeprefix("mx_room_"):
            key = ((key ^ ord(char)) * 1099511628211) & ((1 << 64) - 1)
        # Older SQLite writers accepted either a signed integer or unsigned text.
        return "matrix", (str(key), str(key - (1 << 64) if key >= 1 << 63 else key))
    return None


def _text_content(content) -> str:
    if isinstance(content, str):
        return content[:4000]
    if isinstance(content, list):
        return "\n".join(
            part["text"] for part in content
            if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str)
        )[:4000]
    return ""


class LegacyChat:
    def __init__(self, path: Path | None):
        self.path = path

    def _rows(self, sql: str, args: tuple) -> list | None:
        if self.path is None or not self.path.is_file():
            return None
        try:
            uri = self.path.resolve().as_uri() + "?mode=ro"
            with closing(sqlite3.connect(uri, uri=True, timeout=0.5)) as db:
                return db.execute(sql, args).fetchall()
        except (OSError, sqlite3.Error):
            return None

    def thread(self, room: str, sender: str, message_id: str, now: float) -> tuple[str, list[dict]]:
        target = legacy_chat_keys(room)
        if not target:
            return "", []
        platform, keys = target
        where = f"platform_key=? AND chat_id IN ({','.join('?' for _ in keys)})"
        if not message_id and sender:
            rows = self._rows(
                f"SELECT message_id FROM recent_user_threads WHERE {where} AND sender_id=? "
                "AND recent_at>=? ORDER BY recent_at DESC LIMIT 1",
                (platform, *keys, sender, now - RECENT_THREAD_SECONDS),
            )
            message_id = str(rows[0][0]) if rows else ""
        if not message_id:
            return "", []
        rows = self._rows(
            f"SELECT messages_json FROM threads WHERE {where} AND message_id=? "
            "AND (?='' OR sender_id=?) ORDER BY id DESC LIMIT 1",
            (platform, *keys, message_id, sender, sender),
        )
        try:
            transcript = json.loads(rows[0][0]) if rows else []
        except (TypeError, ValueError):
            return "", []
        if not isinstance(transcript, list):
            return "", []
        messages = []
        for row in transcript:
            if isinstance(row, dict) and row.get("role") in ("user", "assistant"):
                content = _text_content(row.get("content"))
                if content.strip():
                    messages.append({"role": row["role"], "content": content})
        return (message_id, messages[-32:]) if messages else ("", [])
