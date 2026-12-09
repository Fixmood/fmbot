"""SQLite persistence for goals, messages, traces, and approval gates."""
from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
import time
import uuid
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from pathlib import Path

from .legacy_chat import LegacyChat, RECENT_THREAD_SECONDS


class StateStore:
    def __init__(self, db_path: Path, legacy_db_path: Path | None = None):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._group_runs_lock = threading.Lock()
        self._group_runs = {}
        self._agent_runs = {}
        self._thread = ContextVar("fmbot_thread", default=None)
        self.legacy = LegacyChat(legacy_db_path)
        self._init_db()

    @asynccontextmanager
    async def group_run(self, conv_key: str):
        key = (asyncio.get_running_loop(), conv_key)
        with self._group_runs_lock:
            lock, users = self._group_runs.get(key, (None, 0))
            if lock is None:
                lock = asyncio.Lock()
            self._group_runs[key] = (lock, users + 1)
        try:
            async with lock:
                yield
        finally:
            with self._group_runs_lock:
                _, users = self._group_runs[key]
                if users == 1:
                    del self._group_runs[key]
                else:
                    self._group_runs[key] = (lock, users - 1)

    def _conn(self) -> sqlite3.Connection:
        c = sqlite3.connect(str(self.db_path), timeout=10.0)
        c.row_factory = sqlite3.Row
        return c

    def _init_db(self) -> None:
        with self._lock, self._conn() as c:
            c.executescript(
                """
                CREATE TABLE IF NOT EXISTS messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    conv_key TEXT NOT NULL,
                    sender_id TEXT NOT NULL,
                    sender_name TEXT DEFAULT '',
                    role TEXT NOT NULL,
                    content TEXT NOT NULL,
                    created_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_msg_conv ON messages(conv_key, id);

                CREATE TABLE IF NOT EXISTS goals (
                    id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    instruction TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'active',
                    interval_min INTEGER NOT NULL DEFAULT 60,
                    last_run_at REAL NOT NULL DEFAULT 0,
                    last_result TEXT DEFAULT '',
                    created_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS approvals (
                    id TEXT PRIMARY KEY,
                    kind TEXT NOT NULL,
                    title TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    conv_key TEXT DEFAULT '',
                    created_at REAL NOT NULL,
                    decided_at REAL NOT NULL DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS traces (
                    id TEXT PRIMARY KEY,
                    source TEXT NOT NULL,
                    conv_key TEXT NOT NULL,
                    prompt TEXT NOT NULL,
                    steps_json TEXT NOT NULL,
                    final_answer TEXT NOT NULL,
                    provider TEXT DEFAULT '',
                    duration_ms INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS room_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    conv_key TEXT NOT NULL,
                    sender_id TEXT NOT NULL,
                    sender_name TEXT DEFAULT '',
                    content TEXT NOT NULL,
                    created_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_rlog_conv ON room_logs(conv_key, id);
                CREATE INDEX IF NOT EXISTS idx_rlog_conv_ts ON room_logs(conv_key, created_at);
                CREATE INDEX IF NOT EXISTS idx_rlog_ts ON room_logs(created_at);
                CREATE INDEX IF NOT EXISTS idx_rlog_sender ON room_logs(sender_id, created_at);

                CREATE TABLE IF NOT EXISTS sent_messages (
                    room TEXT NOT NULL, message_id TEXT NOT NULL,
                    sent_at REAL NOT NULL, PRIMARY KEY(room, message_id)
                );
                CREATE INDEX IF NOT EXISTS sent_messages_recent ON sent_messages(room, sent_at);
                CREATE TABLE IF NOT EXISTS chat_threads (
                    thread_key TEXT PRIMARY KEY, room TEXT NOT NULL, sender TEXT NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS chat_threads_recent ON chat_threads(room,sender,updated_at);
                CREATE TABLE IF NOT EXISTS sent_threads (
                    room TEXT NOT NULL, message_id TEXT NOT NULL, thread_key TEXT NOT NULL,
                    PRIMARY KEY(room,message_id)
                );
                CREATE TABLE IF NOT EXISTS kv_state (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS reminders (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    room TEXT NOT NULL, sender_id TEXT NOT NULL, body TEXT NOT NULL,
                    due_at REAL NOT NULL, ready_at REAL NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
                    claim TEXT NOT NULL DEFAULT '', lease_until REAL NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS reminders_ready ON reminders(ready_at);
                CREATE TABLE IF NOT EXISTS proactive_state (
                    room TEXT PRIMARY KEY, day TEXT NOT NULL, sent_count INTEGER NOT NULL,
                    last_sent_at REAL NOT NULL, last_log_id INTEGER NOT NULL,
                    claim TEXT NOT NULL, lease_until REAL NOT NULL
                );
                """
            )

    @contextmanager
    def agent_run(self, room: str):
        started, stop = time.monotonic(), threading.Event()
        with self._lock:
            self._agent_runs.setdefault(room, {})[stop] = started
        try:
            yield stop
        finally:
            with self._lock:
                del self._agent_runs[room][stop]
                if not self._agent_runs[room]:
                    del self._agent_runs[room]

    def stop_agents(self, room: str) -> int:
        with self._lock:
            running = [stop for stop in self._agent_runs.get(room, {}) if not stop.is_set()]
            for stop in running:
                stop.set()
            return len(running)

    def agent_status(self, room: str) -> tuple[int, int]:
        with self._lock:
            running = self._agent_runs.get(room, {})
            return len(running), int(time.monotonic() - min(running.values())) if running else 0

    def record_sent(self, room: str, message_id: str) -> None:
        if not message_id:
            return
        with self._lock, self._conn() as c:
            now = time.time()
            c.execute("INSERT OR IGNORE INTO sent_messages VALUES(?,?,?)", (room, message_id, now))
            current = self._thread.get()
            if current and current[0] == room:
                c.execute(
                    "INSERT OR IGNORE INTO sent_threads SELECT ?,?,thread_key FROM chat_threads WHERE thread_key=? AND room=?",
                    (room, message_id, current[1], room),
                )

    def recent_sent(self, room: str, all_recent: bool) -> list[str]:
        with self._lock, self._conn() as c:
            rows = c.execute("SELECT message_id FROM sent_messages WHERE room=? AND sent_at>=? ORDER BY sent_at DESC LIMIT ?",
                             (room, time.time() - 120, 50 if all_recent else 1)).fetchall()
        return [row[0] for row in rows]

    def forget_sent(self, room: str, message_id: str) -> None:
        with self._lock, self._conn() as c:
            c.execute("DELETE FROM sent_messages WHERE room=? AND message_id=?", (room, message_id))
            c.execute("DELETE FROM sent_threads WHERE room=? AND message_id=?", (room, message_id))

    def is_bot_reply(self, room: str, message_id: str) -> bool:
        if not message_id:
            return False
        with self._lock, self._conn() as c:
            found = c.execute("SELECT 1 FROM sent_messages WHERE room=? AND message_id=?", (room, message_id)).fetchone()
        return bool(found or (
            not self.get_kv(f"thread_reset:{room}") and self.legacy.thread(room, "", message_id, time.time())[0]
        ))

    def current_thread(self, room: str) -> str:
        current = self._thread.get()
        return current[1] if current and current[0] == room else ""

    @contextmanager
    def conversation_thread(self, room: str, sender: str, reply: str = ""):
        if not sender:
            yield
            return
        now = time.time()
        with self._lock, self._conn() as c:
            if reply:
                row = c.execute(
                    "SELECT t.thread_key FROM sent_threads a JOIN chat_threads t USING(thread_key) "
                    "WHERE a.room=? AND a.message_id=? AND t.room=? AND t.sender=?", (room, reply, room, sender),
                ).fetchone()
            else:
                row = c.execute(
                    "SELECT thread_key FROM chat_threads WHERE room=? AND sender=? AND updated_at>=? "
                    "ORDER BY updated_at DESC LIMIT 1", (room, sender, now - RECENT_THREAD_SECONDS),
                ).fetchone()
        key = row[0] if row else f"thread:{uuid.uuid4().hex}"
        if not row:
            reset = self.get_kv(f"thread_reset:{room}")
            legacy_id, history = ("", []) if reset else self.legacy.thread(room, sender, reply, now)
            with self._lock, self._conn() as c:
                if not c.execute("SELECT 1 FROM kv_state WHERE key=?", (f"thread_reset:{room}",)).fetchone():
                    if not history and not reply and not c.execute(
                        "SELECT 1 FROM chat_threads WHERE room=? AND sender=?", (room, sender),
                    ).fetchone():
                        # Bootstrap the sender's existing fmbot turns once without importing other members' prompts.
                        previous = c.execute(
                            "WITH recent AS (SELECT id, role, content, sender_id, "
                            "LAG(sender_id) OVER (ORDER BY id) AS previous_sender, "
                            "LAG(role) OVER (ORDER BY id) AS previous_role FROM messages "
                            "WHERE conv_key=? AND created_at>=?) "
                            "SELECT role,content FROM recent WHERE (role='user' AND sender_id=?) OR "
                            "(role='assistant' AND previous_role='user' AND previous_sender=?) ORDER BY id DESC LIMIT 32",
                            (room, now - RECENT_THREAD_SECONDS, sender, sender),
                        ).fetchall()
                        history = [dict(row) for row in reversed(previous)]
                    c.executemany(
                        "INSERT INTO messages(conv_key,sender_id,role,content,created_at) VALUES(?,?,?,?,?)",
                        [(key, sender, msg["role"], msg["content"], now) for msg in history],
                    )
                    if legacy_id:
                        c.execute("INSERT OR IGNORE INTO sent_threads VALUES(?,?,?)", (room, legacy_id, key))
                c.execute("INSERT INTO chat_threads VALUES(?,?,?,?)", (key, room, sender, now if history else 0))
        token = self._thread.set((room, key))
        try:
            yield
        finally:
            self._thread.reset(token)

    def reset_conversation(self, room: str) -> None:
        with self._lock, self._conn() as c:
            c.execute("DELETE FROM messages WHERE conv_key=? OR conv_key IN (SELECT thread_key FROM chat_threads WHERE room=?)", (room, room))
            c.execute("DELETE FROM chat_threads WHERE room=?", (room,))
            c.execute("DELETE FROM sent_threads WHERE room=?", (room,))
            c.execute("INSERT OR REPLACE INTO kv_state VALUES(?,?,?)", (f"thread_reset:{room}", "1", time.time()))

    def record_turn(self, room: str, sender: str, question: str, answer: str) -> None:
        thread = self.current_thread(room)
        now = time.time()
        with self._lock, self._conn() as c:
            if thread and not c.execute(
                "UPDATE chat_threads SET updated_at=? WHERE thread_key=? AND room=?", (now, thread, room),
            ).rowcount:
                return
            keys = (room, thread) if thread else (room,)
            c.executemany(
                "INSERT INTO messages(conv_key,sender_id,role,content,created_at) VALUES(?,?,?,?,?)",
                [(key, s, role, text, now) for key in keys for s, role, text in (
                    (sender, "user", question), ("fmbot", "assistant", answer),
                )],
            )

    def schedule(self, room: str, sender_id: str, args: dict) -> dict:
        if not room or not sender_id:
            return {"ok": False, "error": "提醒需要当前会话和发送者身份。"}
        op = args.get("op")
        now = time.time()
        with self._lock, self._conn() as c:
            if op == "create":
                delay, body = args.get("delay_seconds"), args.get("prompt")
                if (type(delay) is not int or not 1 <= delay <= 2**31 - 1
                        or not isinstance(body, str) or not body.strip()):
                    return {"ok": False, "error": "请输入有效的延时秒数和提醒正文。"}
                due_at = now + delay
                row = c.execute(
                    "INSERT INTO reminders(room,sender_id,body,due_at,ready_at) VALUES(?,?,?,?,?)",
                    (room, sender_id, body.strip(), due_at, due_at),
                )
                return {"ok": True, "schedule_id": row.lastrowid, "remaining_seconds": delay}
            if op == "list":
                rows = c.execute(
                    "SELECT id,body,due_at,attempts FROM reminders WHERE room=? AND sender_id=? ORDER BY due_at,id",
                    (room, sender_id),
                ).fetchall()
                return {"ok": True, "reminders": [
                    {"schedule_id": row["id"], "prompt": row["body"],
                     "remaining_seconds": max(0, int(row["due_at"] - now)), "failed": row["attempts"] >= 5}
                    for row in rows
                ]}
            if op == "delete":
                reminder_id = args.get("schedule_id")
                if type(reminder_id) is not int or not 1 <= reminder_id <= 2**63 - 1:
                    return {"ok": False, "error": "请输入有效的提醒 ID。"}
                removed = c.execute(
                    "DELETE FROM reminders WHERE id=? AND room=? AND sender_id=? AND lease_until<=?",
                    (reminder_id, room, sender_id, now),
                ).rowcount
                return {"ok": True} if removed else {"ok": False, "error": "未找到可取消的提醒。"}
        return {"ok": False, "error": "op 必须是 create、list 或 delete。"}

    def claim_reminder(self, now: float) -> dict | None:
        with self._lock, self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            row = c.execute(
                "SELECT * FROM reminders WHERE ready_at<=? AND lease_until<=? AND attempts<5 "
                "ORDER BY ready_at,id LIMIT 1", (now, now),
            ).fetchone()
            if row is None:
                return None
            claim = uuid.uuid4().hex
            c.execute("UPDATE reminders SET claim=?,lease_until=? WHERE id=?", (claim, now + 120, row["id"]))
            return {**dict(row), "claim": claim}

    def finish_reminder(self, reminder: dict, result: str, now: float) -> None:
        key = (reminder["id"], reminder["claim"])
        with self._lock, self._conn() as c:
            if result == "sent":
                c.execute("DELETE FROM reminders WHERE id=? AND claim=?", key)
            elif result == "deferred":
                c.execute("UPDATE reminders SET ready_at=?,lease_until=0,claim='' WHERE id=? AND claim=?",
                          (now + 60, *key))
            else:
                c.execute(
                    "UPDATE reminders SET attempts=attempts+1,ready_at=?,lease_until=0,claim='' WHERE id=? AND claim=?",
                    (now + 30 * 2 ** reminder["attempts"], *key),
                )

    def proactive_context(self, room: str) -> list[dict]:
        with self._lock, self._conn() as c:
            rows = c.execute(
                "SELECT id,sender_id,content,created_at FROM room_logs WHERE conv_key=? "
                "ORDER BY created_at DESC,id DESC LIMIT 8", (room,),
            ).fetchall()
        return [dict(row) for row in reversed(rows)]

    def claim_proactive(self, room: str, day: str, log_id: int, now: float) -> str:
        with self._lock, self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            row = c.execute("SELECT * FROM proactive_state WHERE room=?", (room,)).fetchone()
            count = row["sent_count"] if row and row["day"] == day else 0
            last_sent = row["last_sent_at"] if row else 0
            if (count >= 20 or now - last_sent < 35 * 60
                    or (row and (row["last_log_id"] >= log_id or row["lease_until"] > now))):
                return ""
            claim = uuid.uuid4().hex
            c.execute("INSERT OR REPLACE INTO proactive_state VALUES(?,?,?,?,?,?,?)",
                      (room, day, count, last_sent, log_id, claim, now + 180))
            return claim

    def reserve_proactive_send(self, room: str, claim: str, now: float) -> bool:
        with self._lock, self._conn() as c:
            return bool(c.execute(
                "UPDATE proactive_state SET sent_count=sent_count+1,last_sent_at=? "
                "WHERE room=? AND claim=? AND lease_until>? AND sent_count<20 AND last_sent_at<=?",
                (now, room, claim, now, now - 35 * 60),
            ).rowcount)

    def finish_proactive(self, room: str, claim: str) -> None:
        with self._lock, self._conn() as c:
            c.execute("UPDATE proactive_state SET claim='',lease_until=0 WHERE room=? AND claim=?", (room, claim))

    def add_message(self, conv_key: str, sender_id: str, role: str, content: str, sender_name: str = "") -> None:
        with self._lock, self._conn() as c:
            c.execute(
                "INSERT INTO messages(conv_key, sender_id, sender_name, role, content, created_at) VALUES(?,?,?,?,?,?)",
                (conv_key, sender_id, sender_name, role, content, time.time()),
            )

    def recent_messages(self, conv_key: str, limit: int = 16) -> list[dict]:
        with self._lock, self._conn() as c:
            rows = c.execute(
                "SELECT sender_id, sender_name, role, content, created_at FROM messages WHERE conv_key=? ORDER BY created_at DESC, id DESC LIMIT ?",
                (conv_key, max(1, int(limit))),
            ).fetchall()
        return [dict(r) for r in reversed(rows)]

    def add_goal(self, title: str, instruction: str, interval_min: int = 60) -> dict:
        gid = f"goal_{uuid.uuid4().hex[:10]}"
        now = time.time()
        with self._lock, self._conn() as c:
            c.execute(
                "INSERT INTO goals(id, title, instruction, status, interval_min, created_at) VALUES(?,?,?,?,?,?)",
                (gid, title.strip(), instruction.strip(), "active", max(5, int(interval_min)), now),
            )
        return {"id": gid, "title": title, "status": "active", "interval_min": interval_min}

    def list_goals(self, status: str = "") -> list[dict]:
        with self._lock, self._conn() as c:
            if status:
                rows = c.execute("SELECT * FROM goals WHERE status=? ORDER BY created_at DESC", (status,)).fetchall()
            else:
                rows = c.execute("SELECT * FROM goals ORDER BY created_at DESC").fetchall()
        return [dict(r) for r in rows]

    def update_goal(self, goal_id: str, status: str | None = None, last_result: str | None = None, touched: bool = False) -> bool:
        sets: list[str] = []
        vals: list[object] = []
        if status is not None:
            sets.append("status=?")
            vals.append(status)
        if last_result is not None:
            sets.append("last_result=?")
            vals.append(last_result[:1000])
        if touched:
            sets.append("last_run_at=?")
            vals.append(time.time())
        if not sets:
            return False
        vals.append(goal_id)
        with self._lock, self._conn() as c:
            cur = c.execute(f"UPDATE goals SET {', '.join(sets)} WHERE id=?", vals)
            return cur.rowcount > 0

    def create_approval(self, kind: str, title: str, payload: dict, conv_key: str = "") -> dict:
        aid = f"apr_{uuid.uuid4().hex[:10]}"
        now = time.time()
        with self._lock, self._conn() as c:
            c.execute(
                "INSERT INTO approvals(id, kind, title, payload_json, status, conv_key, created_at) VALUES(?,?,?,?,?,?,?)",
                (aid, kind, title, json.dumps(payload, ensure_ascii=False), "pending", conv_key, now),
            )
        return {"id": aid, "kind": kind, "title": title, "status": "pending", "created_at": now}

    def list_approvals(self, status: str = "") -> list[dict]:
        with self._lock, self._conn() as c:
            if status:
                rows = c.execute("SELECT * FROM approvals WHERE status=? ORDER BY created_at DESC LIMIT 50", (status,)).fetchall()
            else:
                rows = c.execute("SELECT * FROM approvals ORDER BY created_at DESC LIMIT 50").fetchall()
        out = []
        for r in rows:
            d = dict(r)
            try:
                d["payload"] = json.loads(d.pop("payload_json", "{}") or "{}")
            except Exception:
                d["payload"] = {}
            out.append(d)
        return out

    def decide_approval(self, aid: str, approve: bool) -> dict | None:
        st = "approved" if approve else "rejected"
        with self._lock, self._conn() as c:
            row = c.execute("SELECT * FROM approvals WHERE id=?", (aid,)).fetchone()
            if not row:
                return None
            updated = c.execute(
                "UPDATE approvals SET status=?, decided_at=? WHERE id=? AND status='pending'",
                (st, time.time(), aid),
            )
            if not updated.rowcount:
                return None
            d = dict(row)
            d["status"] = st
            try:
                d["payload"] = json.loads(d.pop("payload_json", "{}") or "{}")
            except Exception:
                d["payload"] = {}
            return d

    def record_trace(self, source: str, conv_key: str, prompt: str, steps: list[dict], final_answer: str, provider: str, duration_ms: int) -> str:
        tid = f"tr_{uuid.uuid4().hex[:12]}"
        with self._lock, self._conn() as c:
            c.execute(
                "INSERT INTO traces(id, source, conv_key, prompt, steps_json, final_answer, provider, duration_ms, created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                (tid, source, conv_key, prompt[:1500], json.dumps(steps, ensure_ascii=False)[:16000], final_answer[:4000], provider, int(duration_ms), time.time()),
            )
        return tid

    def list_traces(self, limit: int = 20) -> list[dict]:
        with self._lock, self._conn() as c:
            rows = c.execute("SELECT * FROM traces ORDER BY created_at DESC LIMIT ?", (max(1, min(100, int(limit))),)).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            try:
                d["steps"] = json.loads(d.pop("steps_json", "[]") or "[]")
            except Exception:
                d["steps"] = []
            out.append(d)
        return out

    def get_kv(self, key: str, default: str = "") -> str:
        with self._lock, self._conn() as c:
            row = c.execute("SELECT value FROM kv_state WHERE key=?", (key,)).fetchone()
        return str(row["value"]) if row else default

    def set_kv(self, key: str, value: str) -> None:
        with self._lock, self._conn() as c:
            c.execute(
                "INSERT INTO kv_state(key, value, updated_at) VALUES(?,?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                (key, value, time.time()),
            )

    def add_room_log(self, conv_key: str, sender_id: str, sender_name: str, content: str, *, created_at: float | None = None) -> None:
        txt = " ".join((content or "").split()).strip()[:600]
        if not txt or not conv_key:
            return
        with self._lock, self._conn() as c:
            c.execute(
                "INSERT INTO room_logs(conv_key, sender_id, sender_name, content, created_at) VALUES(?,?,?,?,?)",
                (conv_key, str(sender_id or ""), str(sender_name or "")[:60], txt,
                 time.time() if created_at is None else created_at),
            )

    def recent_room_logs(self, conv_key: str, limit: int = 25, keyword: str = "") -> list[dict]:
        lim = max(1, min(80, int(limit)))
        kw = (keyword or "").strip()
        with self._lock, self._conn() as c:
            if kw:
                like = f"%{kw}%"
                rows = c.execute(
                    "SELECT sender_id, sender_name, content, created_at FROM room_logs "
                    "WHERE conv_key=? AND (content LIKE ? OR sender_name LIKE ?) ORDER BY created_at DESC, id DESC LIMIT ?",
                    (conv_key, like, like, lim),
                ).fetchall()
            else:
                rows = c.execute(
                    "SELECT sender_id, sender_name, content, created_at FROM room_logs "
                    "WHERE conv_key=? ORDER BY created_at DESC, id DESC LIMIT ?",
                    (conv_key, lim),
                ).fetchall()
        return [dict(r) for r in reversed(rows)]

    def search_room_logs(
        self,
        keyword: str = "",
        conv_key: str = "",
        sender: str = "",
        limit: int = 30,
        before_ts: float = 0.0,
    ) -> dict:
        lim = max(1, min(100, int(limit)))
        where = ["1=1"]
        params: list[object] = []
        ck = (conv_key or "").strip()
        if ck and ck != "all":
            where.append("conv_key=?")
            params.append(ck)
        kw = (keyword or "").strip()
        if kw:
            where.append("content LIKE ?")
            params.append(f"%{kw}%")
        snd = (sender or "").strip()
        if snd:
            where.append("(sender_id=? OR sender_name LIKE ?)")
            params.extend([snd, f"%{snd}%"])
        if before_ts and float(before_ts) > 0:
            where.append("created_at < ?")
            params.append(float(before_ts))
        wsql = " WHERE " + " AND ".join(where)
        with self._lock, self._conn() as c:
            total = int(c.execute("SELECT COUNT(*) FROM room_logs" + wsql, tuple(params)).fetchone()[0])
            rows = c.execute(
                "SELECT conv_key, sender_id, sender_name, content, created_at FROM room_logs"
                + wsql
                + " ORDER BY created_at DESC, id DESC LIMIT ?",
                tuple(params) + (lim,),
            ).fetchall()
        return {"total": total, "rows": [dict(r) for r in reversed(rows)]}
