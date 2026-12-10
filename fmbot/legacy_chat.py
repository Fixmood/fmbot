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

    def rich_thread(self, room: str, sender: str, message_id: str) -> list[dict]:
        target = legacy_chat_keys(room)
        if not target or not sender or not message_id:
            return []
        platform, keys = target
        scope = f"platform_key=? AND chat_id IN ({','.join('?' for _ in keys)}) AND sender_id=?"
        args = (platform, *keys, sender)
        rows = self._rows(
            f"SELECT message_id,thread_id,parent_chat_id,parent_message_id,messages_json FROM threads "
            f"WHERE {scope} AND (message_id=? OR thread_id=(SELECT thread_id FROM threads WHERE {scope} "
            "AND message_id=? ORDER BY id DESC LIMIT 1)) ORDER BY id", (*args, message_id, *args, message_id),
        )
        if not rows:
            # Older exports did not carry lineage columns.
            rows = self._rows(f"SELECT message_id,NULL,NULL,NULL,messages_json FROM threads WHERE {scope} AND message_id=?",
                              (*args, message_id))
        found = {}
        pending = list(rows or [])
        while pending:
            mid, thread_id, parent_chat, parent, payload = pending.pop()
            if mid in found:
                continue
            try:
                transcript = json.loads(payload)
            except (TypeError, ValueError):
                continue
            found[mid] = {"message_id": str(mid), "thread_id": thread_id, "parent_chat_id": parent_chat,
                          "parent_message_id": parent, "transcript": transcript}
            if parent and (parent_chat is None or str(parent_chat) in keys) and parent not in found:
                parents = self._rows(
                    f"SELECT message_id,thread_id,parent_chat_id,parent_message_id,messages_json FROM threads "
                    f"WHERE {scope} AND message_id=? ORDER BY id DESC LIMIT 1", (*args, parent),
                )
                pending.extend(parents or [])
        return list(found.values())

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
        if not rows:
            return "", []
        try:
            transcript = json.loads(rows[0][0])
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
        return message_id, messages[-32:]
