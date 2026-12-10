import asyncio
import time
import pytest
from datetime import datetime, timedelta, timezone

from fmbot import matrix, onebot
from fmbot.chat_background import ChatBackground
from fmbot.config import BotConfig, CredentialVault
from fmbot.react import ReactEngine
from fmbot.skill_forge import SkillForge
from fmbot.store import StateStore
from fmbot.tools import ToolRegistry


def setup_chat(tmp_path, llm=None):
    cfg = BotConfig(
        onebot_enabled=True, bot_qq="10000", active_groups=["90001", "90002"], active_users=["20001"],
        matrix_enabled=True, matrix_bot_id="@fm:test", matrix_active_rooms=["!room:test"],
        matrix_qq_bridges={"!room:test": "90001"},
    )
    vault = CredentialVault()
    db = StateStore(tmp_path / "fmbot.db")
    tools = ToolRegistry(cfg, vault, db, SkillForge(tmp_path / "skills", tmp_path / "ws"))
    react = ReactEngine(cfg, vault, db, llm, tools)
    ob = onebot.OneBotClient(cfg, vault, react)
    mx = matrix.MatrixClient(cfg, vault, react, onebot=ob)
    return cfg, db, tools, ob, mx


def test_durable_reminders_deliver_to_origin_and_recheck_whitelist(tmp_path, monkeypatch):
    cfg, store, tools, _, _ = setup_chat(tmp_path)
    qq = {"source": "qq", "chat_kind": "group", "chat_id": "90001", "sender_id": "20001"}
    mx = {"source": "matrix", "chat_kind": "group", "chat_id": "!room:test", "sender_id": "@reader:test"}
    request = {"op": "create", "delay_seconds": 1, "prompt": "[image] https://example.test/p.png"}
    qq_id = tools.execute("schedule", request, qq)["schedule_id"]
    mx_id = tools.execute("schedule", request, mx)["schedule_id"]
    assert tools.execute("schedule", {"op": "list"}, qq)["reminders"][0]["schedule_id"] == qq_id
    assert not tools.execute("schedule", {"op": "delete", "schedule_id": qq_id}, {**qq, "sender_id": "20002"})["ok"]
    assert not tools.execute("schedule", request, {**qq, "chat_kind": "private", "chat_id": "20002"})["ok"]
    held = tools.execute("schedule", request, {**qq, "chat_id": "90002"})["schedule_id"]
    with store._conn() as conn:
        conn.execute("UPDATE reminders SET due_at=1,ready_at=1")

    cfg, reopened, _, ob, matrix_client = setup_chat(tmp_path)
    qq_sends, matrix_sends = [], []

    async def send_qq(action, params):
        qq_sends.append((action, params))
        return {"status": "ok", "data": {"message_id": 325}}

    def send_matrix(method, path, payload, **_):
        matrix_sends.append((method, path, payload))
        return {"event_id": "$reminder"}

    monkeypatch.setattr(ob, "send_action", send_qq)
    monkeypatch.setattr(matrix_client, "_ensure_login_sync", lambda: "test")
    monkeypatch.setattr(matrix_client, "_api_sync", send_matrix)
    cfg.active_groups.remove("90002")
    background = ChatBackground(ob, matrix_client, cfg)
    asyncio.run(background.deliver_due())

    assert qq_sends == [("send_group_msg", {"group_id": 90001, "message": "提醒｜&#91;image&#93; https://example.test/p.png"})]
    assert matrix_sends == [
        ("PUT", f"/_matrix/client/v3/rooms/%21room%3Atest/send/m.room.message/fm-reminder-{mx_id}",
         {"msgtype": "m.text", "body": "提醒｜[image] https://example.test/p.png"}),
    ]
    assert reopened.is_bot_reply("qq_group_90001", "325")
    assert reopened.is_bot_reply("mx_room_!room:test", "$reminder")
    assert not reopened.schedule("qq_group_90001", "20001", {"op": "list"})["reminders"]
    waiting = reopened.schedule("qq_group_90002", "20001", {"op": "list"})["reminders"]
    assert waiting[0]["schedule_id"] == held and not waiting[0]["failed"]

    # A paused room is deferred even after it is added back to the allowlist.
    reopened.set_kv("online:qq_group_90002", "0")
    cfg.active_groups.append("90002")
    background.clock = lambda: time.time() + 61
    asyncio.run(background.deliver_due())
    assert len(qq_sends) == 1
    reopened.set_kv("online:qq_group_90002", "1")
    background.clock = lambda: time.time() + 122
    asyncio.run(background.deliver_due())
    assert qq_sends[-1][1]["group_id"] == 90002


def test_reminder_claim_retry_and_lease_recovery(tmp_path):
    path = tmp_path / "fmbot.db"
    first, second = StateStore(path), StateStore(path)
    room, sender = "qq_group_90001", "20001"
    rid = first.schedule(room, sender, {"op": "create", "delay_seconds": 1, "prompt": "复习"})["schedule_id"]
    epoch = time.time() + 5
    abandoned = first.claim_reminder(epoch)
    assert abandoned["id"] == rid and second.claim_reminder(epoch + 60) is None
    assert not second.schedule(room, sender, {"op": "delete", "schedule_id": rid})["ok"]
    row = second.claim_reminder(epoch + 121)
    assert row["id"] == rid and row["claim"] != abandoned["claim"]
    first.finish_reminder(abandoned, "sent", epoch + 121)
    assert second.schedule(room, sender, {"op": "list"})["reminders"]

    now = epoch + 121
    for i in range(5):
        if i:
            row = second.claim_reminder(now)
        assert row["attempts"] == i
        second.finish_reminder(row, "failed", now)
        retry_delay = 30 * 2**i
        assert second.claim_reminder(now + retry_delay - 1) is None
        now += retry_delay
    assert first.claim_reminder(now + 900) is None
    assert second.schedule(room, sender, {"op": "list"})["reminders"][0]["failed"]


def test_proactive_quiet_hours_scope_activity_and_cooldown(tmp_path, monkeypatch):
    china = timezone(timedelta(hours=8))
    quiet = datetime(2026, 12, 10, 7, 59, tzinfo=china).timestamp()
    clock = [quiet]
    scopes = ["qq:group:90001", "qq:group:99999", "matrix:room:!room:test", "qq:private:20001"]
    model_calls = []

    class LLM:
        def chat(self, messages, *, tools, tier, timeout_s):
            assert tools is None and tier == "fast"
            model_calls.append(messages[-1]["content"])
            return {"ok": True, "content": "这条我也刚看到。"}

    cfg, db, _, ob, mx = setup_chat(tmp_path, LLM())
    monkeypatch.setattr(ob.react.humanlike, "all_scopes", lambda: scopes)
    monkeypatch.setattr(ob.react.humanlike, "is_enabled", lambda kind, chat: chat == "90001")
    sent = []

    async def qq_send(action, params):
        sent.append((action, params))
        return {"status": "ok", "data": {"message_id": len(sent)}}

    monkeypatch.setattr(ob, "send_action", qq_send)
    monkeypatch.setattr(mx, "send_literal_sync", lambda *args: False)
    worker = ChatBackground(ob, mx, cfg, clock=lambda: clock[0])

    def log(room, text):
        with db._conn() as conn:
            conn.execute("INSERT INTO room_logs(conv_key,sender_id,sender_name,content,created_at) VALUES(?,?,?,?,?)",
                         (room, "20002", "群友", text, clock[0]))

    log("qq_group_90001", "群里的新话题")
    log("qq_group_99999", "白名单外消息")
    log("qq_group_90002", "拟人模式未启用")
    asyncio.run(worker.proactive_tick())
    assert not sent and not model_calls

    clock[0] += 60
    asyncio.run(worker.proactive_tick())
    assert len(sent) == 1 and sent[0][1]["group_id"] == 90001
    assert len(model_calls) == 1 and "白名单外消息" not in model_calls[0]
    assert db.recent_room_logs("qq_group_90001")[-1]["content"] == "这条我也刚看到。"

    reopened = StateStore(tmp_path / "fmbot.db")
    ob.react.store = reopened
    worker = ChatBackground(ob, mx, cfg, clock=lambda: clock[0])
    clock[0] += 34 * 60
    log("qq_group_90001", "又一个新话题")
    asyncio.run(worker.proactive_tick())
    assert len(sent) == 1 and len(model_calls) == 1
    clock[0] += 60
    asyncio.run(worker.proactive_tick())
    assert len(sent) == 2

    # A native Matrix room uses the same planner and sends only to Matrix.
    monkeypatch.setattr(ob.react.humanlike, "is_enabled", lambda kind, chat: chat == "!room:test")
    sent_matrix = []
    monkeypatch.setattr(mx, "send_literal_sync", lambda room, text, txn: sent_matrix.append((room, text)) or True)
    log("mx_room_!room:test", "Matrix 新话题")
    asyncio.run(worker.proactive_tick())
    assert sent_matrix == [("!room:test", "这条我也刚看到。")] and len(sent) == 2


def test_proactive_daily_cap_persists_and_resets_next_day(tmp_path):
    path = tmp_path / "fmbot.db"
    store = StateStore(path)
    room = "qq_group_90001"
    china = timezone(timedelta(hours=8))
    start = datetime(2026, 12, 10, 8, tzinfo=china).timestamp()
    for i in range(20):
        now = start + 35 * 60 * i
        claim = store.claim_proactive(room, "2026-12-10", i + 1, now)
        assert store.reserve_proactive_send(room, claim, now)
        assert not store.reserve_proactive_send(room, claim, now)
        store.finish_proactive(room, claim)
    reopened = StateStore(path)
    assert not reopened.claim_proactive(room, "2026-12-10", 21, start + 20 * 35 * 60)
    assert reopened.claim_proactive(room, "2026-12-11", 22, start + 86400)


def test_scheduled_agent_runs_in_origin_only_once_on_delivery_retry(tmp_path, monkeypatch):
    cfg, store, tools, ob, matrix_client = setup_chat(tmp_path)
    cfg.owner_ids = ["20001"]
    scope = {"source": "qq", "chat_kind": "group", "chat_id": "90001", "sender_id": "20001"}
    args = {"op": "create", "delay_seconds": 1, "prompt": "查一查待办", "mode": "agent"}
    assert not tools.execute("schedule", args, scope)["ok"]
    assert tools.execute("schedule", args, {**scope, "is_owner": True})["ok"]
    with store._conn() as conn:
        conn.execute("UPDATE reminders SET due_at=1,ready_at=1")
    now = [time.time()]
    runs, sent = [], []

    def run(prompt, **opts):
        runs.append((prompt, opts))
        assert store.current_thread(opts["conv_key"])
        return {"ok": True, "answer": "任务结果"}

    async def send(action, params):
        sent.append((action, params))
        return {"status": "failed" if len(sent) == 1 else "ok"}

    monkeypatch.setattr(ob.react, "run", run)
    monkeypatch.setattr(ob, "send_action", send)
    bg = ChatBackground(ob, matrix_client, cfg, clock=lambda: now[0])
    asyncio.run(bg.deliver_due())
    now[0] += 31
    asyncio.run(bg.deliver_due())
    assert runs == [("查一查待办", {**scope, "conv_key": "qq_group_90001", "is_owner": True})]
    assert len(sent) == 2 and sent[0] == sent[1] == ("send_group_msg", {"group_id": 90001, "message": "定时任务｜任务结果"})
    assert store.schedule("qq_group_90001", "20001", {"op": "list"})["reminders"] == []


def test_interrupted_agent_is_reported_without_reexecution(tmp_path, monkeypatch):
    cfg, store, _, ob, mx = setup_chat(tmp_path)
    room = "qq_group_90001"
    store.schedule(room, "20001", {"op": "create", "delay_seconds": 1, "prompt": "有副作用的操作", "mode": "agent"})
    with store._conn() as conn:
        conn.execute("UPDATE reminders SET ready_at=1,mode='running'")
    sent = []

    async def send(action, params):
        sent.append(params["message"])
        return {"status": "ok"}

    monkeypatch.setattr(ob, "send_action", send)
    monkeypatch.setattr(ob.react, "run", lambda *_, **__: pytest.fail("interrupted operation rerun"))
    asyncio.run(ChatBackground(ob, mx, cfg).deliver_due())
    assert sent == ["定时任务｜上次定时任务中途停止，执行结果未确认。"]


def test_proactive_daily_mood_stays_stable_within_time_block(tmp_path):
    cfg, _, _, ob, mx = setup_chat(tmp_path)
    worker = ChatBackground(ob, mx, cfg)
    tz = timezone(timedelta(hours=8))
    early = datetime(2026, 12, 10, 9, 20, tzinfo=tz)
    assert worker._mood("room", early) == worker._mood("room", early.replace(hour=11))
    assert worker._mood("room", early) != worker._mood("room", early.replace(hour=22))
    cfg.matrix_direct_rooms = ["!room:test"]
    assert list(worker._proactive_rooms(["matrix:room:!room:test"])) == []
