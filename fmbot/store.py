"""SQLite persistence for goals, messages, traces, and approval gates."""
from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from pathlib import Path


class StateStore:
    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._init_db()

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

                CREATE TABLE IF NOT EXISTS kv_state (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at REAL NOT NULL
                );
                """
            )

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
            c.execute("UPDATE approvals SET status=?, decided_at=? WHERE id=?", (st, time.time(), aid))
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

    def add_room_log(self, conv_key: str, sender_id: str, sender_name: str, content: str) -> None:
        txt = " ".join((content or "").split()).strip()[:600]
        if not txt or not conv_key:
            return
        with self._lock, self._conn() as c:
            c.execute(
                "INSERT INTO room_logs(conv_key, sender_id, sender_name, content, created_at) VALUES(?,?,?,?,?)",
                (conv_key, str(sender_id or ""), str(sender_name or "")[:60], txt, time.time()),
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
