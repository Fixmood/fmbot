import asyncio
import threading
import time

from fmbot import chat_commands, matrix, onebot
from fmbot.config import BotConfig, CredentialVault
from fmbot.react import ReactEngine
from fmbot.skill_forge import SkillForge
from fmbot.store import StateStore
from fmbot.tools import ToolRegistry


def make_clients(tmp_path, llm=None):
    cfg = BotConfig(
        bot_qq="10000", owner_ids=["20001"], active_groups=["90001"], active_users=["20001"],
        group_gate_enabled=False, matrix_gate_enabled=False, matrix_enabled=True,
        matrix_active_rooms=["!room:test"], matrix_superusers=["@owner:test"],
    )
    vault = CredentialVault()
    store = StateStore(tmp_path / "state.db")
    tools = ToolRegistry(cfg, vault, store, SkillForge(tmp_path / "skills", tmp_path / "work"))
    react = ReactEngine(cfg, vault, store, llm, tools)
    return onebot.OneBotClient(cfg, vault, react), matrix.MatrixClient(cfg, vault, react)


def qq_event(text, sender=20001, group=90001):
    return {"post_type": "message", "message_type": "group", "group_id": group,
            "user_id": sender, "raw_message": text}


def test_qq_management_commands_and_whitelist(tmp_path, monkeypatch):
    ob, _ = make_clients(tmp_path)
    store = ob.react.store
    replies, transport, domain = [], [], []

    async def send_chunks(kind, target, chunks):
        assert (kind, target) == ("group", 90001)
        replies.extend(chunks)

    async def send_action(action, params):
        transport.append((action, params))
        return {"status": "ok"}

    def backend(url, payload=None, **kwargs):
        domain.append((url, payload))
        if url.endswith("/repeat-follow/check"):
            return {"repeat": True, "text": payload["text"]}
        return {"enabled": payload["enabled"] if payload else True}

    monkeypatch.setattr(ob, "_send_reply_chunks", send_chunks)
    monkeypatch.setattr(ob, "send_action", send_action)
    monkeypatch.setattr(chat_commands, "_http_json", backend)
    monkeypatch.setattr(onebot, "report_domain_event", lambda *args: None)

    async def issue(text, sender=20001):
        event = qq_event(text, sender)
        ok, body, owner, images = ob._should_handle(event)
        assert ok, text
        await ob._dispatch(event, body, owner, images)
        return replies[-1]

    async def exercise():
        assert "仅主人" in await issue("FM下线", sender=20002)

        store.record_sent("qq_group_90001", "51")
        store.record_sent("qq_group_90002", "52")
        store.record_sent("qq_group_90001", "53")
        with store._conn() as db:
            db.execute("UPDATE sent_messages SET sent_at=? WHERE room=? AND message_id=?", (time.time() - 121, "qq_group_90001", "53"))
        assert "已撤回 1 条" in await issue("撤回全部")
        assert store.recent_sent("qq_group_90001", True) == []
        assert store.recent_sent("qq_group_90002", True) == ["52"]
        assert transport == [("delete_msg", {"message_id": 51})]

        assert "下线" in await issue("FM下线")
        assert not ob._should_handle(qq_event("555"))[0]
        assert "上线" in await issue("FM上线")
        assert ob._should_handle(qq_event("555"))[0]
        assert "开启" in await issue("复读开")
        assert "开启" in await issue("复读状态")
        assert await issue("好耶", sender=20002) == "好耶"
        assert "关闭" in await issue("复读关")
        assert not ob._should_handle(qq_event("好耶", sender=20002))[0]
        assert [item[1] for item in domain if item[0].endswith("/repeat-follow/state")] == [
            {"group_id": "90001", "enabled": True}, {"group_id": "90001", "enabled": False},
        ]
        assert "未知快捷指令" in await issue("/not-a-command")

    assert not ob._should_handle(qq_event("FM上线", group=90002))[0]
    assert not ob._should_handle(qq_event("/project", group=90002))[0]
    assert not ob._should_handle(qq_event("/project", sender=20002))[0]
    stranger = {"post_type": "message", "message_type": "private", "user_id": 29999, "raw_message": "撤回"}
    assert not ob._should_handle(stranger)[0]
    asyncio.run(exercise())


def test_bare_stop_cancels_running_agent(tmp_path, monkeypatch):
    entered = threading.Event()
    release = threading.Event()
    tool_calls = []

    class PausedLLM:
        def chat(self, messages, **kwargs):
            entered.set()
            assert release.wait(5)
            return {"ok": True, "content": "", "tool_calls": [
                {"id": "tool1", "name": "typing_domain", "arguments": {"action": "library_stats"}},
            ]}

    ob, _ = make_clients(tmp_path, PausedLLM())
    monkeypatch.setattr(ob.react.tools, "execute", lambda *args, **kwargs: tool_calls.append(args))
    monkeypatch.setattr(onebot, "report_domain_event", lambda *args: None)
    replies = []

    async def send_chunks(kind, target, chunks):
        replies.extend(chunks)

    monkeypatch.setattr(ob, "_send_reply_chunks", send_chunks)

    async def issue(text):
        event = qq_event(text)
        ok, body, owner, images = ob._should_handle(event)
        assert ok
        await ob._dispatch(event, body, owner, images)

    async def exercise():
        running = asyncio.create_task(asyncio.to_thread(
            ob.react.run, "查文库", "qq_group_90001", is_humanlike_override=False,
        ))
        try:
            assert await asyncio.to_thread(entered.wait, 2)
            assert ob.react.store.agent_status("qq_group_90001")[0] == 1
            await issue("/stop")
            assert "停止当前会话的 1 个 Agent 任务" in replies[-1]
        finally:
            release.set()
        assert (await running)["cancelled"]
        assert not tool_calls
        assert ob.react.store.agent_status("qq_group_90001")[0] == 0
        assert not ob.react.store.recent_messages("qq_group_90001")

    asyncio.run(exercise())


def test_matrix_owner_shortcuts_and_native_recall(tmp_path, monkeypatch):
    _, mx = make_clients(tmp_path)
    replies, redactions = [], []

    def send(room, text, *args):
        assert room == "!room:test"
        replies.append(text)
        return {"event_id": "$answer"}

    def redact(method, path, body):
        assert method == "PUT"
        redactions.append(path)
        return {"event_id": "$redaction"}

    monkeypatch.setattr(mx, "send_text_sync", send)
    monkeypatch.setattr(mx, "_api_sync", redact)
    mx.react.store.record_sent("mx_room_!room:test", "$own")
    mx.react.store.record_sent("mx_room_!elsewhere:test", "$other")

    async def exercise():
        for seq, text in enumerate(("/project", "撤回全部")):
            evt = {"type": "m.room.message", "event_id": f"$event{seq}", "sender": "@owner:test",
                   "content": {"msgtype": "m.text", "body": text}}
            ok, cleaned, owner, eid = mx._should_handle_event("!room:test", evt)
            assert ok and owner
            await mx._dispatch("!room:test", evt["sender"], cleaned, owner, eid, admin_command=evt.get("_fm_admin_command"))

    asyncio.run(exercise())
    assert "项目" in replies[0] and "已撤回 1 条" in replies[1]
    assert len(redactions) == 1 and "/redact/%24own/" in redactions[0]
    assert mx.react.store.recent_sent("mx_room_!elsewhere:test", True) == ["$other"]

    spoofed = {"type": "m.room.message", "event_id": "$untrusted", "sender": "@qq_20001:other.test",
               "content": {"msgtype": "m.text", "body": "/approve abc"}}
    assert not mx._should_handle_event("!room:test", spoofed)[0]


def test_retired_bang_commands_do_not_route(tmp_path, monkeypatch):
    ob, mx = make_clients(tmp_path)
    mx.cfg.matrix_direct_rooms = ["!room:test"]
    monkeypatch.setattr(onebot, "report_domain_event", lambda *args: None)
    commands = (
        "!help", "!ping", "!id", "!reload", "!restart", "!title 123 test", "!upgrade",
        "!todo test", "!list", "!done 1", "!rm 1", "!clear", "!remind 10m test", "!reminders", "!unremind 1",
    )
    for index, command in enumerate(commands):
        assert chat_commands.chat_command(command) is None
        assert not ob._should_handle(qq_event(f"[CQ:at,qq=10000] {command}"))[0]
        event = {"type": "m.room.message", "event_id": f"$retired{index}", "sender": "@owner:test",
                 "content": {"msgtype": "m.text", "body": f"FM {command}"}}
        assert not mx._should_handle_event("!room:test", event)[0]
    assert chat_commands.chat_command("fm 干到哪了") is None


def test_retained_restart_approval_executes_at_most_once(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from fmbot import code_agent

    ob, _ = make_clients(tmp_path)
    executed = []

    def mock_run(argv, **kwargs):
        executed.append(argv)
        return SimpleNamespace(returncode=0, stdout="已重启", stderr="")

    monkeypatch.setattr(code_agent.subprocess, "run", mock_run)
    room = "qq_group_90001"
    approval = ob.react.store.create_approval(
        "code_action", "restart", {"action": "restart", "branch": "fmbot.service"}, room,
    )
    command = f"/approve {approval['id']}"
    assert "已重启" in ob.react.try_quick_command(command, room, True, "group", "90001")
    assert "已处理" in ob.react.try_quick_command(command, room, True, "group", "90001")
    assert executed == [["systemctl", "restart", "fmbot.service"]]
