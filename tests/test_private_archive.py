"""私聊归档回归：模拟事件，绝不真发消息。"""
import asyncio
import sqlite3

from fmbot import onebot
from fmbot.config import BotConfig, CredentialVault
from fmbot.react import ReactEngine
from fmbot.skill_forge import SkillForge
from fmbot.store import StateStore
from fmbot.tools import ToolRegistry


def make_ob(tmp_path, monkeypatch):
    cfg = BotConfig(bot_qq="10000", owner_ids=["20001"], active_groups=["90001"],
                    active_users=["20001", "20002"], group_gate_enabled=False)
    cfg.memory_dir = str(tmp_path / "memory")
    legacy_db = tmp_path / "legacy.sqlite3"
    with sqlite3.connect(legacy_db) as conn:
        conn.execute("CREATE TABLE media_files (file_id TEXT PRIMARY KEY, digest TEXT,"
                     " mime_type TEXT, path TEXT, size_bytes INTEGER,"
                     " created_at_unix INTEGER, last_used_at_unix INTEGER)")
    cfg.legacy_db_path = str(legacy_db)
    cfg.legacy_media_root = str(tmp_path / "legacy")
    store = StateStore(tmp_path / "state.db")
    vault = CredentialVault()
    tools = ToolRegistry(cfg, vault, store, SkillForge(tmp_path / "skills", tmp_path / "work"))
    react = ReactEngine(cfg, vault, store, None, tools)
    ob = onebot.OneBotClient(cfg, vault, react)
    monkeypatch.setattr(onebot, "report_domain_event", lambda *a: None)
    return cfg, store, ob


def test_private_inbound_and_reply_archived(tmp_path, monkeypatch):
    cfg, store, ob = make_ob(tmp_path, monkeypatch)
    evt = {"post_type": "message", "message_type": "private", "user_id": 20001,
           "raw_message": "私聊同步测试", "message_id": 42,
           "sender": {"nickname": "Fixmood"}}
    ok, text, is_owner, _ = ob._should_handle(evt)
    assert ok and text == "私聊同步测试" and is_owner
    logs = store.recent_room_logs("qq_priv_20001", limit=10)
    assert any("私聊同步测试" in str(x.get("text") or x.get("content") or "") for x in logs), logs

    sent = []
    class FakeWS:
        async def send(self, payload):
            import json as _json
            req = _json.loads(payload); sent.append((req["action"], req["params"]))
            fut = ob._pending[req["echo"]]
            fut.set_result({"status": "ok", "data": {"message_id": 99}})
    ob._ws = FakeWS()
    asyncio.run(ob._send_reply_chunks("private", 20001, ["收到啦"]))
    assert sent and sent[0][0] == "send_private_msg"
    logs = store.recent_room_logs("qq_priv_20001", limit=10)
    assert any("收到啦" in str(x.get("text") or x.get("content") or "") for x in logs), logs


def test_private_inactive_inbound_still_archived(tmp_path, monkeypatch):
    cfg, store, ob = make_ob(tmp_path, monkeypatch)
    evt = {"post_type": "message", "message_type": "private", "user_id": 29999,
           "raw_message": "新好友私聊", "message_id": 43,
           "sender": {"nickname": "新人"}}
    ok, *_ = ob._should_handle(evt)
    assert not ok  # 未启用不处理，但要同步进后台
    logs = store.recent_room_logs("qq_priv_29999", limit=10)
    assert any("新好友私聊" in str(x.get("text") or x.get("content") or "") for x in logs), logs


def test_direct_private_send_archived(tmp_path, monkeypatch):
    cfg, store, ob = make_ob(tmp_path, monkeypatch)
    class FakeWS:
        async def send(self, payload):
            import json as _json
            req = _json.loads(payload)
            ob._pending[req["echo"]].set_result({"status": "ok", "data": {"message_id": 100}})
    ob._ws = FakeWS()
    # notify_owner/自我介绍/发文等直发路径走 send_action，必须归档
    asyncio.run(ob.send_action("send_private_msg", {"user_id": 20002, "message": "直发通知"}))
    logs = store.recent_room_logs("qq_priv_20002", limit=10)
    assert any("直发通知" in str(x.get("text") or x.get("content") or "") for x in logs), logs
