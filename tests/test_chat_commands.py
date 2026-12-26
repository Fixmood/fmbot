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
        memory_dir=str(tmp_path / "memory"),
        agy_url="http://127.0.0.1:9", codex_url="http://127.0.0.1:9",
        domain_url="http://127.0.0.1:9", onebot_http_url="http://127.0.0.1:9",
    )
    vault = CredentialVault()
    store = StateStore(tmp_path / "state.db")
    tools = ToolRegistry(cfg, vault, store, SkillForge(tmp_path / "skills", tmp_path / "work"))
    react = ReactEngine(cfg, vault, store, llm, tools)
    return onebot.OneBotClient(cfg, vault, react), matrix.MatrixClient(cfg, vault, react)


def qq_event(text, sender=20001, group=90001):
    return {"post_type": "message", "message_type": "group", "group_id": group,
            "user_id": sender, "raw_message": text}


def test_codex_quota_qq_owner_direct_reply(tmp_path, monkeypatch):
    ob, _ = make_clients(tmp_path)
    monkeypatch.setattr(onebot, "report_domain_event", lambda *args, **kwargs: None)
    sent = []

    async def send_chunks(kind, target, chunks):
        sent.extend(chunks)

    def execute(name, args, context):
        assert (name, args, context) == ("account_balance", {"target": "codex"}, {"is_owner": True})
        return {"providers": {"codex": {"ok": True, "usage": {"windows": [
            {"window": "5 小时", "remaining_percent": 84.0, "reset_beijing": "12-10 16:25"}
        ]}}}}

    monkeypatch.setattr(ob, "_send_reply_chunks", send_chunks)
    monkeypatch.setattr(ob.react.tools, "execute", execute)
    request = qq_event("Codex 额度还剩多少")
    assert ob._should_handle(request)[0] and request["_fm_codex_quota"]
    not_owner = qq_event("Codex 额度还剩多少", sender=20002)
    ob._should_handle(not_owner)
    assert "_fm_codex_quota" not in not_owner
    asyncio.run(ob._dispatch(request, "Codex 额度还剩多少", True))
    assert "剩余 84%" in sent[0] and "12-10 16:25" in sent[0]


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
        assert "开启" in await issue("fm 开启这个群的复读")
        assert "仅主人" in await issue("fm 关闭这个群的复读", sender=20002)
        assert "关闭" in await issue("fm 关闭这个群的复读")
        assert [item[1] for item in domain if item[0].endswith("/repeat-follow/state")] == [
            {"group_id": "90001", "enabled": True}, {"group_id": "90001", "enabled": False},
            {"group_id": "90001", "enabled": True}, {"group_id": "90001", "enabled": False},
        ]
        assert not ob._should_handle(qq_event("/not-a-command"))[0]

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
            assert release.wait(10)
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
            assert await asyncio.to_thread(entered.wait, 10)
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


def test_matrix_native_recall_without_bare_owner_shortcuts(tmp_path, monkeypatch):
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
        for seq, text in enumerate(("撤回全部",)):
            evt = {"type": "m.room.message", "event_id": f"$event{seq}", "sender": "@owner:test",
                   "content": {"msgtype": "m.text", "body": text}}
            ok, cleaned, owner, eid = mx._should_handle_event("!room:test", evt)
            assert ok and owner
            await mx._dispatch("!room:test", evt["sender"], cleaned, owner, eid, admin_command=evt.get("_fm_admin_command"), plugin=evt.get("_fm_plugin"))

    asyncio.run(exercise())
    assert "已撤回 1 条" in replies[0]
    assert len(redactions) == 1 and "/redact/%24own/" in redactions[0]
    assert mx.react.store.recent_sent("mx_room_!elsewhere:test", True) == ["$other"]

    spoofed = {"type": "m.room.message", "event_id": "$untrusted", "sender": "@qq_20001:other.test",
               "content": {"msgtype": "m.text", "body": "/approve abc"}}
    assert not mx._should_handle_event("!room:test", spoofed)[0]


def test_old_bang_commands_are_treated_as_addressed_chat(tmp_path, monkeypatch):
    ob, mx = make_clients(tmp_path)
    mx.cfg.matrix_direct_rooms = ["!room:test"]
    monkeypatch.setattr(onebot, "report_domain_event", lambda *args: None)
    commands = (
        "!help", "!ping", "!id", "!reload", "!restart", "!title 123 test", "!upgrade",
        "!todo test", "!list", "!done 1", "!rm 1", "!clear", "!remind 10m test", "!reminders", "!unremind 1",
    )
    for index, command in enumerate(commands):
        assert chat_commands.chat_command(command) is None
        assert ob._should_handle(qq_event(f"[CQ:at,qq=10000] {command}"))[0]
        event = {"type": "m.room.message", "event_id": f"$retired{index}", "sender": "@owner:test",
                 "content": {"msgtype": "m.text", "body": f"FM {command}"}}
        assert mx._should_handle_event("!room:test", event)[0]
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


def test_followup_and_custom_triggers_are_room_and_sender_scoped(tmp_path, monkeypatch):
    ob, mx = make_clients(tmp_path)
    ob.cfg.active_groups.append("90002")
    monkeypatch.setattr(onebot, "report_domain_event", lambda *_, **__: None)
    monkeypatch.setattr(ob.react.humanlike, "is_enabled", lambda *_: False)
    store = ob.react.store
    context = {"conv_key": "qq_group_90001", "chat_id": "90001", "is_owner": True}
    args = {"action": "add", "words": ["hey", "小风"]}
    assert not ob.react.tools.execute("trigger_manage", args, {**context, "is_owner": False})["ok"]
    assert ob.react.tools.execute("trigger_manage", args, context)["words"] == ["hey", "小风"]
    assert ob._should_handle(qq_event("小风，555"))[:2] == (True, "555")
    assert not ob._should_handle(qq_event("heythere"))[0]
    assert not ob._should_handle(qq_event("小风，查资料", group=90002))[0]
    store.open_followup("qq_group_90001", "20001")
    assert not ob._should_handle(qq_event("普通模式不自动接话"))[0]
    monkeypatch.setattr(ob.react.humanlike, "is_enabled", lambda *_: True)
    monkeypatch.setattr(ob, "_group_gate_pass", lambda *_args, **_kwargs: False)
    assert not ob._should_handle(qq_event("别人的普通消息", sender=20002))[0]
    for _ in range(3):
        assert ob._should_handle(qq_event("接着上面的事"))[0]
    assert not ob._should_handle(qq_event("再说一句"))[0]

    store.chat_triggers("mx_room_!room:test", "add", ["小风"])
    evt = {"type": "m.room.message", "event_id": "$trigger", "sender": "@reader:test",
           "content": {"msgtype": "m.text", "body": "小风，555"}}
    assert mx._should_handle_event("!room:test", evt)[0] and evt["_fm_typing_command"]["action"] == "rank_table_image"


def test_task_halt_and_recall_only_cancel_matching_runs(tmp_path):
    ob, mx = make_clients(tmp_path)
    store = ob.react.store
    with store.agent_run("qq_group_90001", "20001", "42") as first, store.agent_run("qq_group_90001", "20002", "43") as second:
        assert "没有" in chat_commands.halt_task(store, "qq_group_90001", "20002", False, "current", "42")
        event = {"post_type": "notice", "notice_type": "group_recall", "group_id": 90001, "user_id": 20001, "message_id": 42}
        assert not ob._should_handle(event)[0]
        assert first.is_set() and not second.is_set()
    with store.agent_run("mx_room_!room:test", "@reader:test", "$in") as run:
        redaction = {"type": "m.room.redaction", "sender": "@other:test", "content": {"redacts": "$in"}}
        assert not mx._should_handle_event("!room:test", redaction)[0] and not run.is_set()
        redaction["sender"] = "@reader:test"
        assert not mx._should_handle_event("!room:test", redaction)[0] and run.is_set()


def test_ingress_combines_short_burst_and_scopes_followup_images():
    from fmbot.ingress import ChatIngress

    ingress = ChatIngress()

    async def exercise():
        head = asyncio.create_task(ingress.merge("qq_group_1", "101", "第一条", ["image1"], wait=0.05))
        await asyncio.sleep(0)
        assert ingress.pending("qq_group_1", "101") and not ingress.pending("qq_group_1", "102")
        assert await ingress.merge("qq_group_1", "101", "第二条", ["image2"], wait=0.05) is None
        assert await head == ("第一条\n第二条", ["image1", "image2"])
        assert not ingress.pending("qq_group_1", "101")

    asyncio.run(exercise())
    ingress.images("qq_group_1", "101", ["image1"], followup=False)
    assert ingress.images("qq_group_1", "101", [], followup=True) == ["image1"]
    assert not ingress.images("qq_group_1", "101", [], followup=False)
    assert not ingress.images("qq_group_2", "101", [], followup=True)
    assert not ingress.images("qq_group_1", "102", [], followup=True)


def test_backend_controls_sync_and_keep_agent_switch_separate(tmp_path, monkeypatch):
    from fmbot import chat_control

    ob, mx = make_clients(tmp_path)
    ob.cfg.matrix_qq_bridges = {"!room:test": "90001"}
    store = ob.react.store
    policy = {"online": False, "updated_at": 1}

    def fetch(url, **_):
        if "/bot-guard/state" in url:
            return {"enabled": True, "accounts": {"20002": "relay bot"}}
        if "/group-state" in url:
            return policy
        if "/repeat-follow/state" in url:
            return {"enabled": True, "global_enabled": True}
        return {"capabilities": {"agent": False, "poke": False, "recall": False}}

    monkeypatch.setattr(chat_control, "_http_json", fetch)
    monkeypatch.setattr(onebot, "report_domain_event", lambda *_, **__: None)
    chat_control.refresh_chat_controls(ob.cfg, store)
    assert store.get_kv("online:mx_room_!room:test") == "0"
    assert store.get_kv("repeat:qq_group_90001") == "1"
    assert not ob._should_handle(qq_event("555"))[0]
    policy["online"] = True
    chat_control.refresh_chat_controls(ob.cfg, store)
    assert ob._should_handle(qq_event("555"))[0]
    assert not ob._should_handle(qq_event("FM 帮我聊天"))[0]
    assert not ob._should_handle(qq_event("FM 555", sender=20002))[0]
    assert chat_control.guarded_bot(store, "@qq_20002:pfeiwu.com", matrix=True)
    assert not chat_control.guarded_bot(store, "@qq_20002:other.test", matrix=True)


def test_legacy_inbound_moderation_and_fix_permissions(tmp_path, monkeypatch):
    ob, _ = make_clients(tmp_path)
    ob.cfg.inbound_delete_patterns = [r"^回收[0-9]+$"]
    decoder = tmp_path / "decode.py"
    decoder.write_text("import sys\nprint('解码：' + sys.argv[1])\n", encoding="utf-8")
    ob.cfg.huma_decode_script = str(decoder)
    replies, actions = [], []

    async def reply(kind, target, chunks):
        replies.extend(chunks)

    async def action(name, payload):
        actions.append((name, payload))
        return {"status": "ok"}

    monkeypatch.setattr(ob, "_send_reply_chunks", reply)
    monkeypatch.setattr(ob, "send_action", action)
    monkeypatch.setattr(onebot, "report_domain_event", lambda *_, **__: None)

    async def exercise():
        for text, sender in (("回收02", 20002), ("*fix abc", 20002), ("*fix abc", 20001)):
            evt = qq_event(text, sender)
            evt["message_id"] = 456
            ok, body, owner, images = ob._should_handle(evt)
            assert ok
            await ob._dispatch(evt, body, owner, images)

    asyncio.run(exercise())
    assert actions == [("delete_msg", {"message_id": 456})]
    assert "只对主人" in replies[0] and replies[1] == "解码：abc"


def test_onebot_receive_resolves_echo_during_blocked_admission(tmp_path, monkeypatch):
    import json

    ob, _ = make_clients(tmp_path)
    ob.cfg.onebot_enabled = True
    ob.cfg.proxy_enabled = False
    entered, release = threading.Event(), threading.Event()

    def admission(evt):
        entered.set()
        assert release.wait(2)
        return False, "", False, []

    class Socket:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return None

        async def __aiter__(self):
            yield json.dumps(qq_event("先做模型准入"))
            try:
                assert await asyncio.to_thread(entered.wait, 1)
                yield json.dumps({"echo": "pending", "status": "ok"})
                assert ob._pending["pending"].done()
            finally:
                ob._running = False
                release.set()

    monkeypatch.setattr(ob, "_should_handle", admission)
    monkeypatch.setattr(onebot.websockets, "connect", lambda *_, **__: Socket())

    async def exercise():
        ob._pending["pending"] = asyncio.get_running_loop().create_future()
        await asyncio.wait_for(ob.run_forever(), timeout=3)
        assert ob._pending["pending"].result()["status"] == "ok"

    asyncio.run(exercise())


def test_status_command_reports_only_sender_or_owner_scope(tmp_path, monkeypatch):
    ob, _ = make_clients(tmp_path)
    store = ob.react.store
    sent = []
    async def send(_kind, _target, chunks):
        sent.extend(chunks)
    monkeypatch.setattr(ob, "_send_reply_chunks", send)
    monkeypatch.setattr(onebot, "report_domain_event", lambda *_, **__: None)

    async def issue(sender, text):
        evt = qq_event(text, sender=sender)
        ok, cleaned, owner, images = ob._should_handle(evt)
        assert ok
        await ob._dispatch(evt, cleaned, owner, images)

    room = "qq_group_90001"
    with store.agent_run(room, "20002") as first, store.agent_run(room, "20003") as second:
        store.update_agent_progress(room, first, phase="读取文件", completed_tools=2)
        store.update_agent_progress(room, second, phase="查询文库", completed_tools=1)
        asyncio.run(issue(20002, "/status"))
        asyncio.run(issue(20001, "任务进度"))
    assert "读取文件" in sent[0] and "查询文库" not in sent[0]
    assert "读取文件" in sent[1] and "查询文库" in sent[1]


def test_recall_open_to_everyone_but_all_stays_owner(tmp_path, monkeypatch):
    ob, _ = make_clients(tmp_path)
    store = ob.react.store
    replies, transport = [], []

    async def send_chunks(kind, target, chunks):
        replies.extend(chunks)

    async def send_action(action, params):
        transport.append((action, params))
        return {"status": "ok"}

    monkeypatch.setattr(ob, "_send_reply_chunks", send_chunks)
    monkeypatch.setattr(ob, "send_action", send_action)
    monkeypatch.setattr(onebot, "report_domain_event", lambda *args: None)

    async def issue(text, sender):
        event = qq_event(text, sender)
        ok, body, owner, images = ob._should_handle(event)
        assert ok, text
        await ob._dispatch(event, body, owner, images)
        return replies[-1] if replies else ""

    async def exercise():
        # Attribute FM replies to conversation threads: 61->20003, 62/64->20002.
        with store._conn() as db:
            db.execute("INSERT INTO chat_threads VALUES(?,?,?,?)", ("thread:a", "qq_group_90001", "20002", 0))
            db.execute("INSERT INTO chat_threads VALUES(?,?,?,?)", ("thread:b", "qq_group_90001", "20003", 0))
            db.executemany("INSERT INTO sent_threads VALUES(?,?,?)", [
                ("qq_group_90001", "61", "thread:b"),
                ("qq_group_90001", "62", "thread:a"),
                ("qq_group_90001", "64", "thread:a"),
            ])
        store.record_sent("qq_group_90001", "61")
        store.record_sent("qq_group_90001", "62")
        store.record_sent("qq_group_90001", "64")
        # non-owner recalls only own conversation's latest, no rate limit
        assert "已撤回 1 条" in await issue("撤回", sender=20002)
        assert transport == [("delete_msg", {"message_id": 64})]
        assert "已撤回 1 条" in await issue("撤回", sender=20002)
        assert transport[-1] == ("delete_msg", {"message_id": 62})
        # own thread exhausted: cannot touch 20003's reply
        assert "没有你对话里可撤回" in await issue("撤回", sender=20002)
        assert len(transport) == 2
        # the other person recalls their own
        assert "已撤回 1 条" in await issue("[CQ:at,qq=10000] 撤回", sender=20003)
        assert transport[-1] == ("delete_msg", {"message_id": 61})
        # recall-all and online stay owner-only
        store.record_sent("qq_group_90001", "63")
        assert "仅主人" in await issue("撤回全部", sender=20004)
        assert "仅主人" in await issue("FM下线", sender=20004)
        assert store.recent_sent("qq_group_90001", True) == ["63"]
        # @ someone else + 撤回 must not trigger at all
        event = qq_event("[CQ:at,qq=20009] 撤回", sender=20002)
        assert not ob._should_handle(event)[0]

    asyncio.run(exercise())
