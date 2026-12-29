"""SQLite persistence for goals, messages, traces, and approval gates."""
from __future__ import annotations

import asyncio
import json
import re
import sqlite3
import threading
import time
import uuid
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from pathlib import Path

from .ingress import ChatIngress
from .legacy_chat import LegacyChat, RECENT_THREAD_SECONDS


_TOOL_OK_STATUSES = {"ok", "segment", "stopped", "empty", "published", "existing", "success", "done"}
_TOOL_FAIL_STATUSES = {"failed", "error", "timeout", "rate_limited"}

def format_log_image_suffix(row: dict) -> str:
    raw = row.get("image_urls")
    if isinstance(raw, list):
        imgs = [u for u in raw if str(u).strip()]
    elif isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            imgs = [u for u in parsed if str(u).strip()] if isinstance(parsed, list) else []
        except (TypeError, ValueError):
            imgs = []
    else:
        imgs = []
    lid = row.get("id")
    if imgs and lid:
        return f" [可查历史图 log_id={lid}, 共{len(imgs)}张]"
    return ""


def normalize_tool_ok(res) -> bool:
    """统一工具成功判定：ok 字段优先，其次 status，最后 error。
    typing/fanqie/qzone 正常返回不带 ok（带 status），不能记失败；
    status=failed 即使没 ok 也必须记失败。"""
    if not isinstance(res, dict):
        return True
    if res.get("ok") is True:
        return True
    if res.get("ok") is False:
        return False
    status = str(res.get("status") or "").strip().lower()
    if status in _TOOL_OK_STATUSES:
        return True
    if status in _TOOL_FAIL_STATUSES:
        return False
    if str(res.get("error") or "").strip():
        return False
    return True


def extract_tool_error(res) -> str:
    """从工具返回里提取真实失败原因：error/detail/message/reason/status 依次兜底。
    历史轨迹 steps 没有 error 字段、只有 preview 里的结果 JSON，也走这里解析，
    避免后台只显示「无错误信息」。"""
    if isinstance(res, str):
        try:
            res = json.loads(res)
        except Exception:
            return res.strip()[:300]
    if not isinstance(res, dict):
        return ""
    for k in ("error", "detail", "message", "reason", "msg"):
        v = res.get(k)
        if isinstance(v, (dict, list)):
            v = json.dumps(v, ensure_ascii=False)
        if str(v or "").strip():
            return str(v).strip()[:300]
    status = str(res.get("status") or "").strip()
    if status and status.lower() in _TOOL_FAIL_STATUSES:
        return f"status={status}（工具未给出具体原因）"
    return ""


class StateStore:
    def __init__(self, db_path: Path, legacy_db_path: Path | None = None):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._group_runs_lock = threading.Lock()
        self._group_runs = {}
        self._typing_runs = {}
        self._agent_runs = {}
        self.ingress = ChatIngress()
        self._thread = ContextVar("fmbot_thread", default=None)
        self.legacy = LegacyChat(legacy_db_path)
        self._init_db()
        try:
            self.backfill_trace_senders()
        except Exception:
            pass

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

    @asynccontextmanager
    async def typing_run(self, conv_key: str):
        """发文专用锁，与模型聊天 group_run 分开。

        2026-12-29 实测：模型在群里查资料回复要 80-170 秒，整段
        持有 group_run；普100/淼200 规则发文排在同一把锁后面，
        会话晚 25-169 秒才创建，看起来就是发文极慢。发文只和
        发文互斥，模型触发的 typing_domain 由 tools.execute 的
        线程锁串行领域调用。
        """
        key = (asyncio.get_running_loop(), conv_key)
        with self._group_runs_lock:
            lock, users = self._typing_runs.get(key, (None, 0))
            if lock is None:
                lock = asyncio.Lock()
            self._typing_runs[key] = (lock, users + 1)
        try:
            async with lock:
                yield
        finally:
            with self._group_runs_lock:
                _, users = self._typing_runs[key]
                if users == 1:
                    del self._typing_runs[key]
                else:
                    self._typing_runs[key] = (lock, users - 1)

    def _conn(self) -> sqlite3.Connection:
        c = sqlite3.connect(str(self.db_path), timeout=10.0)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA busy_timeout=5000")
        c.execute("PRAGMA synchronous=NORMAL")
        return c

    def _conn_ro(self) -> sqlite3.Connection:
        """Independent read-only connection: admin analytics must not hold
        the global store lock across LIKE scans (2026-12-10 audit).
        WAL lets these readers run beside the writer."""
        c = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True, timeout=10.0)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA busy_timeout=5000")
        c.execute("PRAGMA query_only=ON")
        return c

    def _init_db(self) -> None:
        with self._lock, self._conn() as c:
            # One-time journal migration; WAL persists in the DB header.
            c.execute("PRAGMA journal_mode=WAL")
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
                CREATE TABLE IF NOT EXISTS imported_threads (
                    thread_key TEXT NOT NULL, legacy_message_id TEXT NOT NULL, payload TEXT NOT NULL,
                    PRIMARY KEY(thread_key, legacy_message_id)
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
                CREATE TABLE IF NOT EXISTS saved_images (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    keyword TEXT NOT NULL,
                    media_ref TEXT NOT NULL,
                    sha256 TEXT NOT NULL,
                    room TEXT NOT NULL DEFAULT '',
                    sender_id TEXT NOT NULL DEFAULT '',
                    source_message_id TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL,
                    UNIQUE(keyword, sha256)
                );
                CREATE INDEX IF NOT EXISTS idx_saved_images_keyword ON saved_images(keyword, id);
                CREATE TABLE IF NOT EXISTS auto_collect_log (
                    sha256 TEXT PRIMARY KEY,
                    saved_image_id INTEGER NOT NULL DEFAULT 0,
                    room TEXT NOT NULL DEFAULT '',
                    sender_id TEXT NOT NULL DEFAULT '',
                    source_message_id TEXT NOT NULL DEFAULT '',
                    width INTEGER NOT NULL DEFAULT 0,
                    height INTEGER NOT NULL DEFAULT 0,
                    size_bytes INTEGER NOT NULL DEFAULT 0,
                    format TEXT NOT NULL DEFAULT '',
                    tags_json TEXT NOT NULL DEFAULT '[]',
                    created_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_auto_collect_room_time
                    ON auto_collect_log(room, created_at);
                CREATE TABLE IF NOT EXISTS social_events (
                    id TEXT PRIMARY KEY,
                    kind TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    user_id TEXT DEFAULT '',
                    user_name TEXT DEFAULT '',
                    group_id TEXT DEFAULT '',
                    group_name TEXT DEFAULT '',
                    flag TEXT DEFAULT '',
                    sub_type TEXT DEFAULT '',
                    source TEXT DEFAULT '',
                    detail TEXT DEFAULT '',
                    payload_json TEXT DEFAULT '{}',
                    simulated INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL,
                    decided_at REAL NOT NULL DEFAULT 0,
                    decided_by TEXT DEFAULT ''
                );
                CREATE INDEX IF NOT EXISTS idx_social_status ON social_events(status, created_at);
                CREATE INDEX IF NOT EXISTS idx_social_kind ON social_events(kind, created_at);
                CREATE TABLE IF NOT EXISTS tool_calls (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    tool TEXT NOT NULL,
                    ok INTEGER NOT NULL DEFAULT 1,
                    duration_ms INTEGER NOT NULL DEFAULT 0,
                    error TEXT DEFAULT '',
                    source TEXT DEFAULT '',
                    conv_key TEXT DEFAULT '',
                    created_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_tool_calls_tool ON tool_calls(tool, created_at);
                """
            )

            if "image_urls" not in {row["name"] for row in c.execute("PRAGMA table_info(room_logs)")}:
                c.execute("ALTER TABLE room_logs ADD COLUMN image_urls TEXT NOT NULL DEFAULT '[]'")
            _rlog_cols = {row["name"] for row in c.execute("PRAGMA table_info(room_logs)")}
            if "message_id" not in _rlog_cols:
                c.execute("ALTER TABLE room_logs ADD COLUMN message_id TEXT NOT NULL DEFAULT ''")
            if "recalled_at" not in _rlog_cols:
                c.execute("ALTER TABLE room_logs ADD COLUMN recalled_at REAL NOT NULL DEFAULT 0")
            c.execute("CREATE INDEX IF NOT EXISTS idx_rlog_mid ON room_logs(message_id)")
            c.execute("CREATE INDEX IF NOT EXISTS idx_rlog_recalled ON room_logs(recalled_at)")
            columns = {row["name"] for row in c.execute("PRAGMA table_info(reminders)")}
            if "mode" not in columns:
                c.execute("ALTER TABLE reminders ADD COLUMN mode TEXT NOT NULL DEFAULT 'reminder'")
            if "repeat" not in columns:
                c.execute("ALTER TABLE reminders ADD COLUMN repeat TEXT NOT NULL DEFAULT ''")
            trace_columns = {row["name"] for row in c.execute("PRAGMA table_info(traces)")}
            for _col in ("sender_id", "sender_name", "message_id"):
                if _col not in trace_columns:
                    c.execute(f"ALTER TABLE traces ADD COLUMN {_col} TEXT NOT NULL DEFAULT ''")
            c.execute("CREATE INDEX IF NOT EXISTS idx_traces_created ON traces(created_at DESC)")

    @contextmanager
    def agent_run(self, room: str, sender: str = "", message_id: str = ""):
        handle = {"started": time.monotonic(), "sender": sender, "message_id": message_id, "updates": [], "accepting": True}
        stop = threading.Event()
        with self._lock:
            self._agent_runs.setdefault(room, {})[stop] = handle
        try:
            yield stop
        finally:
            with self._lock:
                del self._agent_runs[room][stop]
                if not self._agent_runs[room]:
                    del self._agent_runs[room]

    def stop_agents(self, room: str, *, sender: str = "", message_id: str = "") -> int:
        with self._lock:
            running = [stop for stop, run in self._agent_runs.get(room, {}).items()
                       if not stop.is_set() and (not sender or run["sender"] == sender)
                       and (not message_id or run["message_id"] == message_id)]
            for stop in running:
                stop.set()
            return len(running)

    def steer_agent(self, room: str, sender: str, text: str, reply: str = "") -> bool:
        if not sender or not text.strip():
            return False
        with self._lock:
            for stop, run in reversed(tuple(self._agent_runs.get(room, {}).items())):
                if stop.is_set() or not run["accepting"] or run["sender"] != sender or (reply and run["message_id"] != reply):
                    continue
                if len(run["updates"]) >= 8:
                    return False
                run["updates"].append(text.strip()[:2000])
                return True
        return False

    def take_agent_updates(self, room: str, stop: threading.Event, *, close_if_empty: bool = False) -> list[str]:
        with self._lock:
            run = self._agent_runs.get(room, {}).get(stop)
            if not run:
                return []
            updates, run["updates"] = run["updates"], []
            if close_if_empty and not updates:
                run["accepting"] = False
            return updates

    def update_agent_progress(self, room: str, stop: threading.Event, **progress) -> None:
        with self._lock:
            run = self._agent_runs.get(room, {}).get(stop)
            if run is not None:
                run.update(progress)

    def agent_progress(self, room: str, *, sender: str | None = None, signal: threading.Event | None = None) -> list[dict]:
        with self._lock:
            return [
                {"elapsed": int(time.monotonic() - run["started"]), "turn": run.get("turn", 0),
                 "completed_tools": run.get("completed_tools", 0), "phase": run.get("phase", "准备上下文")}
                for stop, run in self._agent_runs.get(room, {}).items()
                if not stop.is_set() and (sender is None or run["sender"] == sender)
                and (signal is None or signal is stop)
            ]

    def agent_status(self, room: str) -> tuple[int, int]:
        with self._lock:
            running = [run["started"] for stop, run in self._agent_runs.get(room, {}).items() if not stop.is_set()]
            return len(running), int(time.monotonic() - min(running)) if running else 0

    def chat_triggers(self, room: str, action: str = "read", words: list[str] | None = None) -> list[str]:
        key = f"trigger_words:{room}"
        with self._lock, self._conn() as c:
            if action != "read":
                c.execute("BEGIN IMMEDIATE")
            row = c.execute("SELECT value FROM kv_state WHERE key=?", (key,)).fetchone()
            try:
                values = json.loads(row[0]) if row else []
            except ValueError:
                values = []
            current = {word.casefold(): word for word in values if isinstance(word, str) and word} if isinstance(values, list) else {}
            if action in ("set", "reset"):
                current.clear()
            for word in words or []:
                if action in ("set", "add"):
                    current[word.casefold()] = word
                elif action == "remove":
                    current.pop(word.casefold(), None)
            if len(current) > 12:
                raise ValueError("每个会话最多设置 12 个触发词。")
            result = list(current.values())
            if action != "read":
                c.execute("INSERT OR REPLACE INTO kv_state VALUES(?,?,?)", (key, json.dumps(result, ensure_ascii=False), time.time()))
            return result

    def open_followup(self, room: str, sender: str) -> None:
        self.set_kv(f"followup:{room}", json.dumps([sender, time.time() + 120, 3]))

    def claim_followup(self, room: str, sender: str) -> bool:
        key = f"followup:{room}"
        with self._lock, self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            row = c.execute("SELECT value FROM kv_state WHERE key=?", (key,)).fetchone()
            if not row:
                return False
            expected, until, remaining = json.loads(row[0])
            if sender != expected or until < time.time() or not remaining:
                return False
            c.execute("UPDATE kv_state SET value=? WHERE key=?", (json.dumps([expected, until, remaining - 1]), key))
            return True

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

    def recent_sent(self, room: str, all_recent: bool, sender: str = "") -> list[str]:
        # sender="" means unrestricted (owner). Otherwise only FM replies
        # recorded under that sender's conversation thread are eligible;
        # unattributed sends (rules/system) stay owner-only.
        with self._lock, self._conn() as c:
            if sender:
                rows = c.execute(
                    "SELECT s.message_id FROM sent_messages s "
                    "JOIN sent_threads st ON st.room=s.room AND st.message_id=s.message_id "
                    "JOIN chat_threads t ON t.thread_key=st.thread_key "
                    "WHERE s.room=? AND s.sent_at>=? AND t.room=? AND t.sender=? "
                    "ORDER BY s.sent_at DESC LIMIT ?",
                    (room, time.time() - 120, room, str(sender), 50 if all_recent else 1)).fetchall()
            else:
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
            rich = self.legacy.rich_thread(room, sender, legacy_id or reply) if not reset else []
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
                    c.executemany("INSERT OR IGNORE INTO imported_threads VALUES(?,?,?)",
                                  [(key, item["message_id"], json.dumps(item, ensure_ascii=False)) for item in rich])
                c.execute("INSERT INTO chat_threads VALUES(?,?,?,?)", (key, room, sender, now if history else 0))
        token = self._thread.set((room, key))
        try:
            yield
        finally:
            self._thread.reset(token)

    def reset_conversation(self, room: str) -> None:
        with self._lock, self._conn() as c:
            c.execute("DELETE FROM messages WHERE conv_key=? OR conv_key IN (SELECT thread_key FROM chat_threads WHERE room=?)", (room, room))
            c.execute("DELETE FROM imported_threads WHERE thread_key IN (SELECT thread_key FROM chat_threads WHERE room=?)", (room,))
            c.execute("DELETE FROM kv_state WHERE key IN (SELECT 'thread_tools:' || thread_key FROM chat_threads WHERE room=?)", (room,))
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

    def thread_tags(self, thread: str) -> list[str]:
        return json.loads(self.get_kv(f"thread_tools:{thread}", "[]")) if thread else []

    def enable_thread_tags(self, room: str, tags: list[str]) -> list[str] | None:
        thread = self.current_thread(room)
        if not thread:
            return None
        key = f"thread_tools:{thread}"
        with self._lock, self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            if c.execute("SELECT 1 FROM chat_threads WHERE thread_key=? AND room=?", (thread, room)).fetchone() is None:
                return None
            row = c.execute("SELECT value FROM kv_state WHERE key=?", (key,)).fetchone()
            result = sorted(set(json.loads(row[0]) if row else []) | set(tags))
            c.execute("INSERT OR REPLACE INTO kv_state VALUES(?,?,?)", (key, json.dumps(result), time.time()))
            return result

    def imported_context(self, thread: str) -> list[dict]:
        with self._lock, self._conn() as c:
            return [json.loads(row[0]) for row in c.execute(
                "SELECT payload FROM imported_threads WHERE thread_key=? ORDER BY rowid DESC", (thread,),
            )]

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
                mode = args.get("mode", "reminder")
                if mode not in ("reminder", "agent"):
                    return {"ok": False, "error": "未知调度模式。"}
                due_at = now + delay
                row = c.execute(
                    "INSERT INTO reminders(room,sender_id,body,due_at,ready_at,mode) VALUES(?,?,?,?,?,?)",
                    (room, sender_id, body.strip(), due_at, due_at, mode),
                )
                return {"ok": True, "schedule_id": row.lastrowid, "remaining_seconds": delay}
            if op == "list":
                rows = c.execute(
                    "SELECT id,body,due_at,attempts,mode FROM reminders WHERE room=? AND sender_id=? ORDER BY due_at,id",
                    (room, sender_id),
                ).fetchall()
                return {"ok": True, "reminders": [
                    {"schedule_id": row["id"], "prompt": row["body"], "mode": row["mode"],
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

    def start_scheduled_agent(self, reminder: dict, now: float) -> bool:
        with self._lock, self._conn() as c:
            return bool(c.execute(
                "UPDATE reminders SET mode='running', lease_until=? WHERE id=? AND claim=? AND mode='agent'",
                (now + 3600, reminder["id"], reminder["claim"]),
            ).rowcount)

    def save_scheduled_answer(self, reminder: dict, answer: str) -> None:
        with self._lock, self._conn() as c:
            c.execute("UPDATE reminders SET mode='answer',body=? WHERE id=? AND claim=?",
                      (answer, reminder["id"], reminder["claim"]))

    def finish_reminder(self, reminder: dict, result: str, now: float) -> None:
        key = (reminder["id"], reminder["claim"])
        with self._lock, self._conn() as c:
            if result == "sent" and reminder.get("repeat") == "daily":
                nxt = reminder["due_at"] + 86400
                while nxt <= now:
                    nxt += 86400
                c.execute("UPDATE reminders SET due_at=?,ready_at=?,attempts=0,lease_until=0,claim='' "
                          "WHERE id=? AND claim=?", (nxt, nxt, *key))
            elif result == "sent":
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

    def record_trace(self, source: str, conv_key: str, prompt: str, steps: list[dict], final_answer: str, provider: str, duration_ms: int,
                     sender_id: str = "", sender_name: str = "", message_id: str = "") -> str:
        tid = f"tr_{uuid.uuid4().hex[:12]}"
        with self._lock, self._conn() as c:
            c.execute(
                "INSERT INTO traces(id, source, conv_key, prompt, steps_json, final_answer, provider, duration_ms, created_at, sender_id, sender_name, message_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (tid, source, conv_key, prompt[:1500], json.dumps(steps, ensure_ascii=False)[:16000], final_answer[:4000], provider, int(duration_ms), time.time(),
                 str(sender_id or "")[:80], str(sender_name or "")[:80], str(message_id or "")[:80]),
            )
        return tid

    @staticmethod
    def _trace_norm(text: str) -> str:
        s = re.sub(r"\[CQ:[^\]]*\]", "", str(text or ""))
        s = re.sub(r"^\[引用[^\]]*\]\s*", "", s)
        return re.sub(r"\s+", "", s).strip().lower()

    def backfill_trace_senders(self) -> dict:
        """旧轨迹回填发送者：优先 messages 精确匹配（conv+prompt+时间），
        其次 room_logs 时间窗内文本包含匹配；匹配不到不编造。已回填的不重复处理。"""
        filled = 0
        with self._lock, self._conn() as c:
            rows = c.execute(
                "SELECT id, conv_key, prompt, duration_ms, created_at FROM traces WHERE sender_id='' ORDER BY created_at DESC"
            ).fetchall()
            total_missing = len(rows)
            for t in rows:
                sid = sname = ""
                m = c.execute(
                    "SELECT sender_id, sender_name, created_at FROM messages WHERE conv_key=? AND role='user' AND content=? "
                    "ORDER BY ABS(created_at-?) LIMIT 1",
                    (t["conv_key"], t["prompt"], t["created_at"]),
                ).fetchone()
                if m and abs(float(m["created_at"]) - float(t["created_at"])) < 3600 and str(m["sender_id"] or "") not in ("", "fmbot", "user"):
                    if str(m["sender_id"]) == "owner":
                        # 主人经后台/测试台触发：私聊会话可确定 QQ，其余只标主人不编造头像
                        priv = re.fullmatch(r"qq_priv_(\d+)", str(t["conv_key"] or ""))
                        sid, sname = (priv.group(1), "") if priv else ("owner", "主人")
                    else:
                        sid, sname = str(m["sender_id"]), str(m["sender_name"] or "")
                if not sid:
                    lo = float(t["created_at"]) - (int(t["duration_ms"] or 0) / 1000 + 600)
                    cands = c.execute(
                        "SELECT sender_id, sender_name, content FROM room_logs WHERE conv_key=? AND created_at BETWEEN ? AND ? "
                        "AND sender_name!='FM' ORDER BY created_at DESC LIMIT 200",
                        (t["conv_key"], lo, float(t["created_at"]) + 5),
                    ).fetchall()
                    nprompt = self._trace_norm(t["prompt"])
                    for r in cands:
                        nc = self._trace_norm(r["content"])
                        if len(nc) >= 2 and (nc in nprompt or nprompt[:60] in nc):
                            sid, sname = str(r["sender_id"] or ""), str(r["sender_name"] or "")
                            break
                if sid and not sname:
                    r = c.execute(
                        "SELECT sender_name FROM room_logs WHERE sender_id=? AND sender_name!='' AND sender_name!='FM' "
                        "ORDER BY created_at DESC LIMIT 1", (sid,),
                    ).fetchone()
                    if r:
                        sname = str(r["sender_name"] or "")
                if sid:
                    c.execute("UPDATE traces SET sender_id=?, sender_name=? WHERE id=? AND sender_id=''",
                              (sid[:80], sname[:80], t["id"]))
                    filled += 1
            total = int(c.execute("SELECT COUNT(*) FROM traces").fetchone()[0])
            with_sender = int(c.execute("SELECT COUNT(*) FROM traces WHERE sender_id!=''").fetchone()[0])
        return {"filled": filled, "was_missing": total_missing, "total": total, "with_sender": with_sender}

    def daily_work(self, start: float, end: float, group_id: str = "") -> dict:
        """日报 FM 出工：sent_messages 的 qq_group_* 为真实发出条数。"""
        room = f"qq_group_{group_id}" if group_id else None
        with self._conn_ro() as c:
            if room:
                rows = c.execute("SELECT room,COUNT(*) n FROM sent_messages WHERE sent_at>=? AND sent_at<? AND room=? GROUP BY room",(start,end,room)).fetchall()
            else:
                rows = c.execute("SELECT room,COUNT(*) n FROM sent_messages WHERE sent_at>=? AND sent_at<? AND room LIKE 'qq_group_%' GROUP BY room",(start,end)).fetchall()
            replies = sum(int(r[1] or 0) for r in rows)
            if room:
                ask = c.execute("SELECT sender_id,COALESCE(NULLIF(MAX(sender_name),''),sender_id),COUNT(*) FROM messages WHERE role='user' AND created_at>=? AND created_at<? AND conv_key=? GROUP BY sender_id ORDER BY 3 DESC LIMIT 5",(start,end,room)).fetchall()
            else:
                ask = c.execute("SELECT sender_id,COALESCE(NULLIF(MAX(sender_name),''),sender_id),COUNT(*) FROM messages WHERE role='user' AND created_at>=? AND created_at<? AND conv_key LIKE 'qq_group_%' GROUP BY sender_id ORDER BY 3 DESC LIMIT 5",(start,end)).fetchall()
        return {"replies": replies, "active_groups": len(rows),
                "top_askers": [{"sender_id": str(r[0]), "sender_name": str(r[1] or r[0]), "count": int(r[2] or 0)} for r in ask]}

    def list_traces(self, limit: int = 20, offset: int = 0) -> list[dict]:
        lim = max(1, min(200, int(limit or 20)))
        off = max(0, int(offset or 0))
        with self._conn_ro() as c:
            rows = c.execute(
                "SELECT * FROM traces ORDER BY created_at DESC LIMIT ? OFFSET ?", (lim, off)
            ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            try:
                d["steps"] = json.loads(d.get("steps_json") or "[]")
            except Exception:
                d["steps"] = []
            out.append(d)
        return out

    def traces_page(self, limit: int = 100, offset: int = 0) -> dict:
        lim = max(1, min(200, int(limit or 100)))
        off = max(0, int(offset or 0))
        with self._conn_ro() as c:
            total = int(c.execute("SELECT COUNT(*) FROM traces").fetchone()[0])
        return {"traces": self.list_traces(lim, off), "total": total, "limit": lim, "offset": off,
                "stats": self.trace_stats_today()}

    def trace_stats_today(self) -> dict:
        """今日统计：Asia/Shanghai 自然日 0 点起全量轨迹；失败=任一步 ok=false 或带 error；
        P50/P90 为今日 duration_ms 分位数（线性插值，样本不足时为 0）。"""
        import datetime as _dt
        tz = _dt.timezone(_dt.timedelta(hours=8))
        now = _dt.datetime.now(tz)
        start = _dt.datetime(now.year, now.month, now.day, tzinfo=tz).timestamp()
        with self._conn_ro() as c:
            rows = c.execute(
                "SELECT duration_ms, steps_json FROM traces WHERE created_at>=? ORDER BY duration_ms",
                (start,),
            ).fetchall()
        durations = sorted(int(r["duration_ms"] or 0) for r in rows)
        fail = 0
        for r in rows:
            try:
                steps = json.loads(r["steps_json"] or "[]")
            except Exception:
                steps = []
            if any(isinstance(st, dict) and (st.get("ok") is False or st.get("error")) for st in steps):
                fail += 1
        def pct(p: float) -> int:
            if not durations:
                return 0
            if len(durations) == 1:
                return durations[0]
            k = (len(durations) - 1) * p
            lo, hi = int(k), min(int(k) + 1, len(durations) - 1)
            return int(round(durations[lo] + (durations[hi] - durations[lo]) * (k - lo)))
        return {"day": now.strftime("%Y-%m-%d"), "tz": "Asia/Shanghai", "count": len(rows),
                "fail": fail, "p50_ms": pct(0.5), "p90_ms": pct(0.9)}


    # ── unified-fix: tool enable/disable + call stats ──
    def tool_disabled(self) -> dict:
        try:
            v=json.loads(self.get_kv("tool_disabled","{}") or "{}")
            return v if isinstance(v,dict) else {}
        except Exception:
            return {}
    def set_tool_enabled(self, name: str, enabled: bool, actor: str="admin") -> dict:
        name=str(name or "").strip()
        if not name: return {"ok":False,"error":"missing tool name"}
        d=self.tool_disabled()
        if enabled: d.pop(name,None)
        else: d[name]={"disabled_at":time.time(),"by":actor}
        self.set_kv("tool_disabled",json.dumps(d,ensure_ascii=False))
        return {"ok":True,"name":name,"enabled":bool(enabled)}
    def record_tool_call(self, tool: str, ok: bool, duration_ms: int=0, error: str="", source: str="", conv_key: str="") -> None:
        try:
            with self._lock, self._conn() as c:
                c.execute("INSERT INTO tool_calls(tool,ok,duration_ms,error,source,conv_key,created_at) VALUES(?,?,?,?,?,?,?)",
                          (str(tool),1 if ok else 0,int(duration_ms or 0),str(error or "")[:300],str(source or ""),str(conv_key or ""),time.time()))
        except Exception:
            pass
    def tool_stats(self) -> dict:
        """Real stats: tool_calls table + historical traces steps (dedup by time window is imperfect;
        traces before tool_calls existed are counted, recent traces may double-count only if both recorded.
        To avoid double count, traces counted only when tool_calls empty for that tool? Simpler: merge with
        trace steps older than first tool_call, or all traces if no tool_calls."""
        out={}
        try:
            with self._conn_ro() as c:
                first=c.execute("SELECT MIN(created_at) FROM tool_calls").fetchone()[0]
                for r in c.execute("SELECT tool,COUNT(*) n,SUM(ok) ok_n,MAX(created_at) last_at,AVG(duration_ms) avg_ms FROM tool_calls GROUP BY tool"):
                    out[r["tool"]]={"calls":int(r["n"]),"ok":int(r["ok_n"] or 0),"last_at":float(r["last_at"] or 0),"avg_ms":round(float(r["avg_ms"] or 0),1),"recent":[],"daily7":[0]*7}
                for r in c.execute("SELECT tool,ok,duration_ms,error,source,created_at FROM tool_calls ORDER BY created_at DESC LIMIT 400"):
                    e=out.setdefault(r["tool"],{"calls":0,"ok":0,"last_at":0,"avg_ms":0,"recent":[],"daily7":[0]*7})
                    if len(e["recent"])<8:
                        e["recent"].append({"ok":bool(r["ok"]),"duration_ms":int(r["duration_ms"] or 0),"error":r["error"] or "","source":r["source"] or "","created_at":float(r["created_at"] or 0)})
                _today=time.localtime(); _day0=time.mktime((_today.tm_year,_today.tm_mon,_today.tm_mday,0,0,0,0,0,-1))
                for r in c.execute("SELECT tool,created_at FROM tool_calls WHERE created_at>=?",(_day0-6*86400,)):
                    _idx=int((float(r["created_at"])-(_day0-6*86400))//86400)
                    if 0<=_idx<7:
                        out.setdefault(r["tool"],{"calls":0,"ok":0,"last_at":0,"avg_ms":0,"recent":[],"daily7":[0]*7})["daily7"][_idx]+=1
                # historical traces
                q="SELECT steps_json,created_at,source FROM traces ORDER BY created_at DESC LIMIT 500"
                for r in c.execute(q):
                    ts=float(r["created_at"] or 0)
                    if first and ts>=float(first):
                        continue
                    try: steps=json.loads(r["steps_json"] or "[]")
                    except Exception: continue
                    if not isinstance(steps,list): continue
                    for st in steps:
                        if not isinstance(st,dict): continue
                        name=str(st.get("tool") or st.get("name") or "").strip()
                        if not name: continue
                        ok=st.get("ok")
                        # 历史轨迹 ok 口径错误（无 ok 字段记失败）：按 preview 里的 status/ok 重判
                        preview=str(st.get("preview") or "")
                        if '"status": "failed"' in preview or '"status":"failed"' in preview:
                            ok=False
                        elif any(f'"status": "{x}"' in preview or f'"status":"{x}"' in preview for x in _TOOL_OK_STATUSES):
                            ok=True
                        elif '"ok": true' in preview or '"ok":true' in preview:
                            ok=True
                        if ok is None: ok=not bool(st.get("error"))
                        e=out.setdefault(name,{"calls":0,"ok":0,"last_at":0,"avg_ms":0,"recent":[],"daily7":[0]*7})
                        e["calls"]+=1; e["ok"]+=1 if ok else 0
                        _idx=int((ts-(_day0-6*86400))//86400)
                        if 0<=_idx<7: e["daily7"][_idx]+=1
                        e["last_at"]=max(e["last_at"],ts)
                        if len(e["recent"])<8:
                            e["recent"].append({"ok":bool(ok),"duration_ms":int(st.get("duration_ms") or 0),"error":(str(st.get("error") or "") or ("" if ok else extract_tool_error(preview)))[:300],"source":r["source"] or "trace","created_at":ts})
        except Exception:
            pass
        for e in out.values():
            e.setdefault("daily7",[0]*7)
            e["recent"]=sorted(e["recent"],key=lambda x:-x["created_at"])[:8]
            e["fail"]=e["calls"]-e["ok"]
            e["success_rate"]=round(e["ok"]/e["calls"]*100,1) if e["calls"] else None
        return out
    # ── goals CRUD ──
    def delete_goal(self, goal_id: str) -> bool:
        with self._lock, self._conn() as c:
            return c.execute("DELETE FROM goals WHERE id=?",(goal_id,)).rowcount>0
    def edit_goal(self, goal_id: str, title=None, instruction=None, interval_min=None, status=None) -> dict|None:
        sets=[];vals=[]
        if title is not None:
            if not str(title).strip(): return None
            sets.append("title=?");vals.append(str(title).strip()[:200])
        if instruction is not None:
            if not str(instruction).strip(): return None
            sets.append("instruction=?");vals.append(str(instruction).strip()[:2000])
        if interval_min is not None:
            sets.append("interval_min=?");vals.append(max(5,min(10080,int(interval_min))))
        if status is not None:
            if status not in ("active","paused","completed"): return None
            sets.append("status=?");vals.append(status)
        if not sets: return None
        vals.append(goal_id)
        with self._lock, self._conn() as c:
            if not c.execute(f"UPDATE goals SET {', '.join(sets)} WHERE id=?",vals).rowcount: return None
            row=c.execute("SELECT * FROM goals WHERE id=?",(goal_id,)).fetchone()
            return dict(row) if row else None
    # ── social events ──
    def add_social_event(self, kind: str, *, status: str="pending", user_id: str="", user_name: str="",
                         group_id: str="", group_name: str="", flag: str="", sub_type: str="",
                         source: str="", detail: str="", payload: dict|None=None, simulated: bool=False) -> dict:
        # dedup pending same kind+flag/user/group within 7d
        now=time.time()
        with self._lock, self._conn() as c:
            if status=="pending" and flag:
                row=c.execute("SELECT * FROM social_events WHERE kind=? AND flag=? AND status='pending' ORDER BY created_at DESC LIMIT 1",(kind,flag)).fetchone()
                if row: return dict(row)
            eid=f"soc_{uuid.uuid4().hex[:12]}"
            c.execute("INSERT INTO social_events(id,kind,status,user_id,user_name,group_id,group_name,flag,sub_type,source,detail,payload_json,simulated,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                      (eid,kind,status,str(user_id),str(user_name)[:80],str(group_id),str(group_name)[:120],str(flag),str(sub_type),str(source),str(detail)[:500],json.dumps(payload or {},ensure_ascii=False),1 if simulated else 0,now))
            row=c.execute("SELECT * FROM social_events WHERE id=?",(eid,)).fetchone()
            return dict(row)
    def list_social_events(self, status: str="", limit: int=100) -> list[dict]:
        with self._lock, self._conn() as c:
            if status:
                rows=c.execute("SELECT * FROM social_events WHERE status=? ORDER BY created_at DESC LIMIT ?",(status,max(1,min(300,int(limit))))).fetchall()
            else:
                rows=c.execute("SELECT * FROM social_events ORDER BY created_at DESC LIMIT ?",(max(1,min(300,int(limit))),)).fetchall()
        out=[]
        for r in rows:
            d=dict(r)
            try: d["payload"]=json.loads(d.pop("payload_json","{}") or "{}")
            except Exception: d["payload"]={}
            d["simulated"]=bool(d.get("simulated"))
            out.append(d)
        return out
    def get_social_event(self, eid: str) -> dict|None:
        with self._lock, self._conn() as c:
            row=c.execute("SELECT * FROM social_events WHERE id=?",(eid,)).fetchone()
        if not row: return None
        d=dict(row)
        try: d["payload"]=json.loads(d.pop("payload_json","{}") or "{}")
        except Exception: d["payload"]={}
        d["simulated"]=bool(d.get("simulated"))
        return d
    def decide_social_event(self, eid: str, status: str, decided_by: str="admin", detail: str="") -> dict|None:
        with self._lock, self._conn() as c:
            cur=c.execute("UPDATE social_events SET status=?,decided_at=?,decided_by=?,detail=CASE WHEN ?<>'' THEN ? ELSE detail END WHERE id=? AND status='pending'",
                          (status,time.time(),decided_by,detail,detail,eid))
            if not cur.rowcount: return None
        return self.get_social_event(eid)
    def social_pending_count(self) -> int:
        try:
            with self._conn_ro() as c:
                return int(c.execute("SELECT COUNT(*) FROM social_events WHERE status='pending'").fetchone()[0])
        except Exception:
            return 0
    def kv_prefix(self, prefix: str) -> dict:
        out={}
        try:
            with self._conn_ro() as c:
                for r in c.execute("SELECT key,value,updated_at FROM kv_state WHERE key LIKE ?",(prefix+"%",)):
                    out[r["key"]]={"value":r["value"],"updated_at":float(r["updated_at"] or 0)}
        except Exception:
            pass
        return out
    def delete_kv(self, key: str) -> None:
        with self._lock, self._conn() as c:
            c.execute("DELETE FROM kv_state WHERE key=?",(key,))

    def add_saved_image(self, keyword: str, media_ref: str, sha256: str, room: str,
                        sender_id: str, source_message_id: str = "") -> bool:
        """Register one image under a keyword; False when this exact image is already saved under it."""
        with self._lock, self._conn() as c:
            cur = c.execute(
                "INSERT OR IGNORE INTO saved_images"
                "(keyword,media_ref,sha256,room,sender_id,source_message_id,created_at) VALUES(?,?,?,?,?,?,?)",
                (keyword, media_ref, sha256, room, sender_id, source_message_id, time.time()),
            )
            return cur.rowcount > 0

    def auto_collect_image(self, media_ref: str, sha256: str, room: str,
                           sender_id: str, source_message_id: str,
                           meta: dict) -> str:
        """自动收集登记（原子）：去重 + 打标过滤 + 每群限额/限频。

        返回 'collected' / 'duplicate' / 'tagged_screenshot' /
        'hourly_limit' / 'daily_limit'。登记进 saved_images 关键词
        「自动收集」并写 auto_collect_log（删登记后同 sha 不再收）。
        """
        from .auto_collect import (AUTO_COLLECT_DAILY_LIMIT,
                                   AUTO_COLLECT_HOURLY_LIMIT,
                                   AUTO_COLLECT_KEYWORD)
        now = time.time()
        with self._lock, self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            if c.execute("SELECT 1 FROM auto_collect_log WHERE sha256=?",
                         (sha256,)).fetchone():
                return "duplicate"
            if c.execute("SELECT 1 FROM saved_images WHERE sha256=?",
                         (sha256,)).fetchone():
                return "duplicate"
            has_tags = c.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' "
                "AND name='saved_image_tags'").fetchone()
            if has_tags:
                tag = c.execute(
                    "SELECT category FROM saved_image_tags WHERE sha256=?",
                    (sha256,)).fetchone()
                if tag and str(tag[0] or "") in ("文字截图", "表情包"):
                    return "tagged_screenshot"
            hour = c.execute(
                "SELECT COUNT(*) FROM auto_collect_log "
                "WHERE room=? AND created_at>=?", (room, now - 3600)).fetchone()[0]
            if hour >= AUTO_COLLECT_HOURLY_LIMIT:
                return "hourly_limit"
            day = c.execute(
                "SELECT COUNT(*) FROM auto_collect_log "
                "WHERE room=? AND created_at>=?", (room, now - 86400)).fetchone()[0]
            if day >= AUTO_COLLECT_DAILY_LIMIT:
                return "daily_limit"
            cur = c.execute(
                "INSERT OR IGNORE INTO saved_images"
                "(keyword,media_ref,sha256,room,sender_id,source_message_id,created_at) "
                "VALUES(?,?,?,?,?,?,?)",
                (AUTO_COLLECT_KEYWORD, media_ref, sha256, room, sender_id,
                 source_message_id, now))
            if not cur.rowcount:
                return "duplicate"
            c.execute(
                "INSERT INTO auto_collect_log"
                "(sha256,saved_image_id,room,sender_id,source_message_id,"
                "width,height,size_bytes,format,tags_json,created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (sha256, cur.lastrowid, room, sender_id, source_message_id,
                 int(meta.get("width") or 0), int(meta.get("height") or 0),
                 int(meta.get("size") or 0), str(meta.get("format") or ""),
                 json.dumps(meta.get("tags") or [], ensure_ascii=False), now))
            return "collected"

    def auto_collect_stats(self) -> dict:
        """自动收集总览：总计/近24h/近1h + 按群计数（后台展示）。"""
        now = time.time()
        try:
            with self._conn_ro() as c:
                total = c.execute("SELECT COUNT(*) FROM auto_collect_log").fetchone()[0]
                day = c.execute(
                    "SELECT COUNT(*) FROM auto_collect_log WHERE created_at>=?",
                    (now - 86400,)).fetchone()[0]
                hour = c.execute(
                    "SELECT COUNT(*) FROM auto_collect_log WHERE created_at>=?",
                    (now - 3600,)).fetchone()[0]
                by_room = {r[0]: int(r[1]) for r in c.execute(
                    "SELECT room,COUNT(*) FROM auto_collect_log GROUP BY room")}
        except Exception:
            return {"total": 0, "last_24h": 0, "last_1h": 0, "by_room": {}}
        return {"total": int(total), "last_24h": int(day),
                "last_1h": int(hour), "by_room": by_room}

    # ── 后台行为管理：定时消息（admin_message）与存图图库 ──
    def admin_schedule_create(self, room: str, text: str, due_at: float, repeat: str = "") -> dict:
        with self._lock, self._conn() as c:
            row = c.execute(
                "INSERT INTO reminders(room,sender_id,body,due_at,ready_at,mode,repeat) "
                "VALUES(?,?,?,?,?,'admin_message',?)",
                (room, "admin", text, due_at, due_at, repeat))
            sid = row.lastrowid
        return next(r for r in self.admin_schedules() if r["id"] == sid)

    def admin_schedules(self) -> list[dict]:
        with self._conn_ro() as c:
            rows = c.execute(
                "SELECT id,room,body,due_at,attempts,repeat,lease_until FROM reminders "
                "WHERE mode='admin_message' ORDER BY due_at,id").fetchall()
        return [{"id": r["id"], "room": r["room"],
                 "group_id": r["room"].removeprefix("qq_group_"),
                 "text": r["body"], "due_at": float(r["due_at"]),
                 "repeat": r["repeat"] or "", "attempts": int(r["attempts"]),
                 "failed": int(r["attempts"]) >= 5} for r in rows]

    def admin_schedule_delete(self, schedule_id: int) -> bool:
        with self._lock, self._conn() as c:
            return bool(c.execute(
                "DELETE FROM reminders WHERE id=? AND mode='admin_message' AND lease_until<=?",
                (schedule_id, time.time())).rowcount)

    def saved_images_admin(self, limit: int = 1000) -> list[dict]:
        """按关键词分组的图库总览；src 走后台既有 /api/v2/media 缩略图。

        自动收集的图带 auto 标记与来源群/尺寸/标签；视觉打标
        （saved_image_tags，夜间任务维护，可能不存在）一并透出。
        """
        with self._conn_ro() as c:
            rows = c.execute(
                "SELECT id,keyword,media_ref,sha256,room,sender_id,created_at "
                "FROM saved_images ORDER BY keyword,id LIMIT ?", (int(limit),)).fetchall()
            auto = {}
            try:
                for r in c.execute(
                        "SELECT sha256,room,width,height,size_bytes,format,"
                        "tags_json,created_at FROM auto_collect_log"):
                    auto[r[0]] = r
            except Exception:
                auto = {}
            tags = {}
            try:
                for r in c.execute(
                        "SELECT sha256,category,tags_json,description "
                        "FROM saved_image_tags"):
                    tags[r[0]] = r
            except Exception:
                tags = {}
        groups: dict[str, dict] = {}
        for r in rows:
            g = groups.setdefault(r["keyword"], {"keyword": r["keyword"], "count": 0, "images": []})
            g["count"] += 1
            img = {
                "id": r["id"], "keyword": r["keyword"], "sha256": r["sha256"],
                "src": "/api/v2/media?id=fm_archive_" + str(r["sha256"]),
                "room": r["room"], "sender_id": r["sender_id"],
                "created_at": float(r["created_at"]), "auto": False, "tags": []}
            a = auto.get(r["sha256"])
            if a is not None:
                try:
                    auto_tags = json.loads(a[6] or "[]")
                except ValueError:
                    auto_tags = []
                img.update(auto=True, room=a[1] or r["room"],
                           width=int(a[2] or 0), height=int(a[3] or 0),
                           size_bytes=int(a[4] or 0), format=a[5] or "",
                           tags=[str(t) for t in auto_tags])
            t = tags.get(r["sha256"])
            if t is not None:
                try:
                    vision_tags = json.loads(t[2] or "[]")
                except ValueError:
                    vision_tags = []
                img["category"] = str(t[1] or "")
                img["description"] = str(t[3] or "")
                img["tags"] = img["tags"] + [str(x) for x in vision_tags
                                              if str(x) not in img["tags"]]
            g["images"].append(img)
        return sorted(groups.values(), key=lambda g: g["keyword"])

    def saved_image_delete(self, image_id: int) -> dict | None:
        """只删索引行，归档媒体文件保留（误删可凭 sha256 恢复登记）。"""
        with self._lock, self._conn() as c:
            row = c.execute("SELECT id,keyword,sha256 FROM saved_images WHERE id=?",
                            (image_id,)).fetchone()
            if row is None:
                return None
            c.execute("DELETE FROM saved_images WHERE id=?", (image_id,))
            return dict(row)

    def saved_images_delete_keyword(self, keyword: str) -> int:
        with self._lock, self._conn() as c:
            return c.execute("DELETE FROM saved_images WHERE keyword=?", (keyword,)).rowcount

    def saved_images_rename_keyword(self, keyword: str, new_keyword: str) -> tuple[int, int]:
        """改名；目标词已有同图时合并去重。返回 (改名数, 合并掉的重复数)。"""
        with self._lock, self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            merged = c.execute(
                "DELETE FROM saved_images WHERE keyword=? AND sha256 IN "
                "(SELECT sha256 FROM saved_images WHERE keyword=?)",
                (keyword, new_keyword)).rowcount
            moved = c.execute("UPDATE saved_images SET keyword=? WHERE keyword=?",
                              (new_keyword, keyword)).rowcount
            return moved, merged

    def saved_images(self, keyword: str) -> list[dict]:
        with self._conn() as c:
            rows = c.execute(
                "SELECT id,keyword,media_ref,sha256,room,sender_id,source_message_id,created_at"
                " FROM saved_images WHERE keyword=? ORDER BY id",
                (keyword,),
            ).fetchall()
        return [dict(row) for row in rows]

    def get_kv(self, key: str, default: str = "") -> str:
        with self._lock, self._conn() as c:
            row = c.execute("SELECT value FROM kv_state WHERE key=?", (key,)).fetchone()
        return str(row["value"]) if row else default

    def compare_and_set_kv(self, key: str, expected: str, value: str) -> bool:
        with self._lock, self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            row = c.execute("SELECT value FROM kv_state WHERE key=?", (key,)).fetchone()
            if (row[0] if row else "{}") != expected:
                return False
            c.execute("INSERT OR REPLACE INTO kv_state VALUES(?,?,?)", (key, value, time.time()))
            return True

    def set_kv(self, key: str, value: str) -> None:
        with self._lock, self._conn() as c:
            c.execute(
                "INSERT INTO kv_state(key, value, updated_at) VALUES(?,?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                (key, value, time.time()),
            )

    def get_hot_config(self) -> dict:
        cfg = {"reply_prefix": "", "trigger_sensitivity": "normal",
               "reply_timeout_sec": 1800, "log_level": "info"}
        try:
            saved = json.loads(self.get_kv("hot_config") or "{}")
            if isinstance(saved, dict):
                cfg.update({k: saved[k] for k in cfg if k in saved})
        except Exception:
            pass
        return cfg

    def set_hot_config(self, patch: dict) -> dict:
        cfg = self.get_hot_config()
        if "reply_prefix" in patch:
            cfg["reply_prefix"] = str(patch["reply_prefix"] or "")[:40]
        if patch.get("trigger_sensitivity") in ("low", "normal", "high"):
            cfg["trigger_sensitivity"] = patch["trigger_sensitivity"]
        if "reply_timeout_sec" in patch:
            try:
                cfg["reply_timeout_sec"] = max(60, min(3600, int(patch["reply_timeout_sec"])))
            except Exception:
                pass
        if patch.get("log_level") in ("debug", "info", "warning", "error"):
            cfg["log_level"] = patch["log_level"]
            import logging as _lg
            _lg.getLogger().setLevel(getattr(_lg, cfg["log_level"].upper()))
        self.set_kv("hot_config", json.dumps(cfg, ensure_ascii=False))
        return cfg

    def add_room_log(self, conv_key: str, sender_id: str, sender_name: str, content: str, *, created_at: float | None = None,
                     image_urls: list[str] | None = None, message_id: str = "") -> int | None:
        txt = " ".join((content or "").split()).strip()[:600]
        if not txt and not image_urls:
            txt = "[图片]"
        if not txt or not conv_key:
            return
        with self._lock, self._conn() as c:
            cursor = c.execute(
                "INSERT INTO room_logs(conv_key, sender_id, sender_name, content, created_at, image_urls, message_id) VALUES(?,?,?,?,?,?,?)",
                (conv_key, str(sender_id or ""), str(sender_name or "")[:60], txt,
                 time.time() if created_at is None else created_at, json.dumps(image_urls or []),
                 str(message_id or "")),
            )
            return cursor.lastrowid

    def mark_room_log_recalled(self, message_id: str, conv_key: str = "") -> dict | None:
        """撤回事件落盘：按 message_id 标记原归档行，返回原行（含图片）供补归档。"""
        if not message_id:
            return None
        with self._lock, self._conn() as c:
            row = c.execute(
                "SELECT id, conv_key, sender_id, sender_name, content, created_at, image_urls "
                "FROM room_logs WHERE message_id=? ORDER BY id DESC LIMIT 1",
                (str(message_id),)).fetchone()
            if row is None:
                return None
            c.execute("UPDATE room_logs SET recalled_at=? WHERE id=? AND recalled_at=0",
                      (time.time(), row[0]))
            try:
                images = json.loads(row[6] or "[]")
            except (TypeError, ValueError):
                images = []
            return {"id": row[0], "conv_key": row[1], "sender_id": row[2],
                    "sender_name": row[3], "content": row[4], "created_at": row[5],
                    "image_urls": images}

    def set_room_log_images(self, log_id: int, images: list[str]) -> None:
        with self._lock, self._conn() as c:
            c.execute("UPDATE room_logs SET image_urls=? WHERE id=?", (json.dumps(images), log_id))

    def update_room_log_content(self, log_id: int, content: str, image_urls: list[str] | None = None) -> None:
        txt = " ".join((content or "").split()).strip()[:600]
        if not log_id or not txt:
            return
        with self._lock, self._conn() as c:
            if image_urls is not None:
                c.execute("UPDATE room_logs SET content=?, image_urls=? WHERE id=?",
                          (txt, json.dumps(image_urls), int(log_id)))
            else:
                c.execute("UPDATE room_logs SET content=? WHERE id=?", (txt, int(log_id)))

    def get_room_log(self, log_id: int) -> dict | None:
        if not log_id:
            return None
        with self._lock, self._conn() as c:
            row = c.execute(
                "SELECT id, conv_key, sender_id, sender_name, content, created_at, image_urls "
                "FROM room_logs WHERE id=?",
                (int(log_id),),
            ).fetchone()
        if row is None:
            return None
        try:
            imgs = json.loads(row["image_urls"] or "[]")
            if not isinstance(imgs, list):
                imgs = []
        except (TypeError, ValueError):
            imgs = []
        return {
            "id": int(row["id"]),
            "conv_key": str(row["conv_key"] or ""),
            "sender_id": str(row["sender_id"] or ""),
            "sender_name": str(row["sender_name"] or ""),
            "content": str(row["content"] or ""),
            "created_at": float(row["created_at"] or 0.0),
            "image_urls": [str(u) for u in imgs if str(u).strip()],
        }

    def room_log_image_refs(self, conv_key: str, sender_id: str = "",
                            since: float = 0.0, until: float = 0.0) -> list[str]:
        """Archived media refs from room logs near a point in time.

        Lets 存图 reuse the copy the background archiver already downloaded
        instead of re-fetching a short-lived QQ image URL.
        """
        sql = ("SELECT image_urls FROM room_logs WHERE conv_key=? "
               "AND image_urls LIKE '%media:fm_archive_%'")
        params: list = [conv_key]
        if sender_id:
            sql += " AND sender_id=?"
            params.append(str(sender_id))
        if since:
            sql += " AND created_at>=?"
            params.append(float(since))
        if until:
            sql += " AND created_at<=?"
            params.append(float(until))
        sql += " ORDER BY created_at DESC, id DESC LIMIT 5"
        with self._lock, self._conn() as c:
            rows = c.execute(sql, params).fetchall()
        for row in rows:
            try:
                images = json.loads(row[0] or "[]")
            except (TypeError, ValueError):
                continue
            refs = [str(x) for x in images
                    if isinstance(x, str) and x.startswith("media:fm_archive_")]
            if refs:
                return refs[:4]
        return []

    def recent_room_logs(
        self,
        conv_key: str,
        limit: int = 25,
        keyword: str = "",
        since_ts: float = 0.0,
        before_ts: float = 0.0,
    ) -> list[dict]:
        lim = max(1, min(250, int(limit)))
        kw = (keyword or "").strip()
        where = ["conv_key=?"]
        params: list[object] = [conv_key]
        if since_ts and float(since_ts) > 0:
            where.append("created_at >= ?")
            params.append(float(since_ts))
        if before_ts and float(before_ts) > 0:
            where.append("created_at < ?")
            params.append(float(before_ts))
        if kw:
            like = f"%{kw}%"
            where.append("(content LIKE ? OR sender_name LIKE ?)")
            params.extend([like, like])
        sql = (
            "SELECT id, sender_id, sender_name, content, created_at, image_urls FROM room_logs "
            "WHERE " + " AND ".join(where) + " ORDER BY created_at DESC, id DESC LIMIT ?"
        )
        params.append(lim)
        with self._lock, self._conn() as c:
            rows = c.execute(sql, tuple(params)).fetchall()
        return [dict(r) for r in reversed(rows)]

    def last_sender_log_ts(self, conv_key: str, sender: str, exclude_within_s: float = 90.0) -> float:
        snd = (sender or "").strip()
        if not conv_key or not snd:
            return 0.0
        cutoff = time.time() - max(0.0, float(exclude_within_s))
        with self._lock, self._conn() as c:
            row = c.execute(
                "SELECT created_at FROM room_logs WHERE conv_key=? "
                "AND (sender_id=? OR sender_name LIKE ?) AND created_at < ? "
                "ORDER BY created_at DESC, id DESC LIMIT 1",
                (conv_key, snd, f"%{snd}%", cutoff),
            ).fetchone()
        return float(row[0]) if row and row[0] else 0.0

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
        elif ck == "all":
            # MX rooms archive bridged QQ messages for sync; the QQ group
            # copy is canonical, so exclude the MX duplicate globally.
            where.append("NOT (conv_key LIKE 'mx_room_%' AND sender_id LIKE '@qq_%')")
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
                "SELECT id, conv_key, sender_id, sender_name, content, created_at, image_urls FROM room_logs"
                + wsql
                + " ORDER BY created_at DESC, id DESC LIMIT ?",
                tuple(params) + (lim,),
            ).fetchall()
        return {"total": total, "rows": [dict(r) for r in reversed(rows)]}
