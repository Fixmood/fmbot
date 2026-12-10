import asyncio
import json
import sqlite3
import time

from fmbot import onebot
from fmbot.config import BotConfig, CredentialVault
from fmbot.react import ReactEngine
from fmbot.skill_forge import SkillForge
from fmbot.store import StateStore
from fmbot.tools import ToolRegistry


def make_legacy_db(path):
    now = int(time.time())
    transcript = [
        {"role": "system", "content": "旧系统提示"},
        {"role": "user", "content": [{"type": "text", "text": "旧问题"}, {"type": "image_url"}]},
        {"role": "tool", "content": "旧工具详情"},
        {"role": "assistant", "content": "旧答复"},
    ]
    room = "!test:example.org"
    # Cosmobot's stableTextId uses FNV-1a over Unicode code points.
    unsigned = 14695981039346656037
    for char in room:
        unsigned = ((unsigned ^ ord(char)) * 1099511628211) % (1 << 64)
    matrix_chat = unsigned if unsigned < 1 << 63 else unsigned - (1 << 64)
    with sqlite3.connect(path) as db:
        db.executescript("""
            CREATE TABLE threads(id INTEGER PRIMARY KEY, platform_key TEXT, chat_id BIGINT,
                 sender_id TEXT, message_id TEXT, messages_json TEXT);
            CREATE TABLE recent_user_threads(platform_key TEXT, chat_id BIGINT, sender_id TEXT,
                 message_id TEXT, recent_at BIGINT);
        """)
        rows = [("qq", 90001, "20001", "55"), ("matrix", matrix_chat, "@reader:example.org", "$old")]
        db.executemany("INSERT INTO threads(platform_key,chat_id,sender_id,message_id,messages_json) VALUES(?,?,?,?,?)",
                       [(*row, json.dumps(transcript)) for row in rows])
        db.executemany("INSERT INTO recent_user_threads VALUES(?,?,?,?,?)", [(*row, now) for row in rows])
    return room


def test_legacy_threads_and_recent_context_are_scoped_and_resettable(tmp_path):
    legacy = tmp_path / "old.db"
    matrix_room = make_legacy_db(legacy)
    original = legacy.read_bytes()
    store = StateStore(tmp_path / "new.db", legacy)
    qq_room = "qq_group_90001"

    assert store.is_bot_reply(qq_room, "55")
    assert not store.is_bot_reply("qq_group_90002", "55")
    with store.conversation_thread(qq_room, "20002", "55"):
        assert not store.recent_messages(store.current_thread(qq_room))

    with store.conversation_thread(qq_room, "20001"):
        qq_thread = store.current_thread(qq_room)
        assert [m["content"] for m in store.recent_messages(qq_thread)] == ["旧问题", "旧答复"]
        store.record_turn(qq_room, "20001", "接着说", "新答复")
        store.record_sent(qq_room, "56")
    with store.conversation_thread("mx_room_" + matrix_room, "@reader:example.org", "$old"):
        thread = store.current_thread("mx_room_" + matrix_room)
        assert [m["content"] for m in store.recent_messages(thread)] == ["旧问题", "旧答复"]

    reopened = StateStore(tmp_path / "new.db", legacy)
    with reopened.conversation_thread(qq_room, "20001", "56"):
        assert reopened.current_thread(qq_room) == qq_thread
        assert reopened.recent_messages(qq_thread)[-1]["content"] == "新答复"
    reopened.reset_conversation(qq_room)
    with reopened.conversation_thread(qq_room, "20001", "55"):
        assert reopened.recent_messages(reopened.current_thread(qq_room)) == []
    assert legacy.read_bytes() == original


def test_existing_local_turns_keep_sender_scope_and_recent_window(tmp_path):
    store = StateStore(tmp_path / "fmbot.db")
    room = "qq_group_90001"
    store.record_turn(room, "20001", "本人的旧问题", "本人的旧答复")
    store.record_turn(room, "20002", "别人的旧问题", "别人的旧答复")

    with store.conversation_thread(room, "20001"):
        thread = store.current_thread(room)
        assert [m["content"] for m in store.recent_messages(thread)] == ["本人的旧问题", "本人的旧答复"]
        store.record_turn(room, "20001", "本次问题", "本次答复")
        store.record_sent(room, "alias")

    with store.conversation_thread(room, "20001"):
        assert store.current_thread(room) == thread

    with store._conn() as db:
        db.execute("UPDATE chat_threads SET updated_at=? WHERE thread_key=?", (time.time() - 1801, thread))

    with store.conversation_thread(room, "20001"):
        fresh = store.current_thread(room)
        assert fresh != thread
        assert not store.recent_messages(fresh)
    with store.conversation_thread(room, "20001", "alias"):
        assert store.current_thread(room) == thread


def test_qq_reply_receives_same_thread_after_restart_and_many_sends(tmp_path, monkeypatch):
    room = "qq_group_90001"
    cfg = BotConfig(bot_qq="10000", active_groups=["90001", "90002"], group_gate_enabled=False)
    vault = CredentialVault()
    path = tmp_path / "fmbot.db"
    observed = []
    outbound = []

    class LLM:
        def chat(self, messages, **kwargs):
            observed.append([item["content"] for item in messages if item["role"] in ("user", "assistant")])
            return {"ok": True, "content": "答复", "tool_calls": []}

    def client():
        store = StateStore(path)
        registry = ToolRegistry(cfg, vault, store, SkillForge(tmp_path / "skills", tmp_path / "ws"))
        react = ReactEngine(cfg, vault, store, LLM(), registry)
        monkeypatch.setattr(react.humanlike, "is_enabled", lambda *args: False)
        ob = onebot.OneBotClient(cfg, vault, react)

        async def send_action(action, params, **kwargs):
            if action == "get_msg":
                return {"status": "ok", "data": {}}
            assert action == "send_group_msg"
            outbound.append(params)
            return {"status": "ok", "data": {"message_id": 600 + len(outbound)}}

        monkeypatch.setattr(ob, "send_action", send_action)
        return ob

    monkeypatch.setattr(onebot, "report_domain_event", lambda *args: None)

    def event(raw, group=90001, sender=20001):
        return {"post_type": "message", "message_type": "group", "group_id": group, "user_id": sender, "raw_message": raw}

    async def handle(ob, evt):
        ok, text, owner, images = ob._should_handle(evt)
        assert ok
        await ob._dispatch(evt, text, owner, images)

    first = client()
    asyncio.run(handle(first, event("FM 初次提问")))
    with first.react.store._conn() as db:
        db.execute("UPDATE sent_messages SET sent_at=? WHERE room=? AND message_id='601'", (time.time() - 3600, room))
        db.executemany("INSERT INTO sent_messages VALUES(?,?,?)", [(room, str(x), time.time()) for x in range(1000, 1300)])
    second = client()
    assert not second._should_handle(event("[CQ:reply,id=601] 其他群", group=90002))[0]
    asyncio.run(handle(second, event("[CQ:reply,id=601] 继续提问")))
    assert observed == [["初次提问"], ["初次提问", "答复", "继续提问"]]
    assert "601" not in second.react.store.recent_sent(room, True)
    assert second.react.store.is_bot_reply(room, "601")


def test_rich_import_preserves_artifacts_and_lineage_without_other_users(tmp_path):
    db_path = tmp_path / "rich.db"
    legacy = [
        {"role": "user", "content": [{"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}],
         "attachments": [{"name": "screen.png", "uri": "res:42"}]},
        {"role": "assistant", "tool_calls": [{"id": "abc", "function": {"name": "search"}}]},
        {"role": "tool", "tool_call_id": "abc", "content": "原工具结果", "resources": ["res:43"]},
    ]
    with sqlite3.connect(db_path) as conn:
        conn.execute("CREATE TABLE threads(id INTEGER PRIMARY KEY, platform_key TEXT, chat_id BIGINT,sender_id TEXT,"
                     "message_id TEXT,thread_id BIGINT,parent_chat_id BIGINT,parent_message_id TEXT,messages_json TEXT)")
        conn.executemany("INSERT INTO threads VALUES(?,?,?,?,?,?,?,?,?)", [
            (1, "qq", 99, "reader", "old1", 1, None, None, json.dumps(legacy)),
            (2, "qq", 99, "reader", "old2", 2, 99, "old1", json.dumps(legacy)),
            (3, "qq", 99, "other", "secret", 2, None, None, json.dumps(legacy)),
        ])
    path = tmp_path / "fmbot.db"
    store = StateStore(path, db_path)
    with store.conversation_thread("qq_group_99", "reader", "old2"):
        thread = store.current_thread("qq_group_99")
        records = {entry["message_id"]: entry for entry in store.imported_context(thread)}
        assert set(records) == {"old1", "old2"}
        assert records["old2"]["parent_message_id"] == "old1"
        assert records["old1"]["transcript"] == legacy
    assert len(StateStore(path, db_path).imported_context(thread)) == 2
    store.reset_conversation("qq_group_99")
    assert not store.imported_context(thread)
