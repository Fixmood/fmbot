from __future__ import annotations

import json
import os
import pwd
import sys
from pathlib import Path

import pytest

from fmbot.autonomy import AutonomyEngine
from fmbot.config import BotConfig, CredentialVault
from fmbot.llm import is_quota_error
from fmbot.react import ReactEngine
from fmbot.sandbox import run_python_sandbox
from fmbot.skill_forge import SkillForge
from fmbot.store import StateStore
from fmbot.tools import ToolRegistry


class MockLLM:
    def __init__(self, script: list[dict]):
        self.script = list(script)
        self.calls: list[dict] = []

    def chat(self, messages, tools=None, tier="smart", timeout_s=75.0, profile=None):
        self.calls.append({"messages": messages, "tools": tools, "tier": tier})
        if self.script:
            return self.script.pop(0)
        return {"ok": True, "provider": "mock", "content": "done", "tool_calls": []}


def test_credential_redaction_and_sandbox_isolation(tmp_path: Path):
    vault = CredentialVault(deepseek_api_key=("sk-" + "dummykey1234567890abcdef"), tavily_keys=[("tvly-" + "dummytoken1234567890")])
    masked = vault.redact(f"leak {'sk-' + 'dummykey1234567890abcdef'} and {'tvly-' + 'dummytoken1234567890'}")
    assert "dummykey1234567890" not in masked
    assert "dummytoken1234567890" not in masked

    # Sandbox must not inherit secrets and must block reading legacy config.toml
    r_env = run_python_sandbox("import os; print(sorted(os.environ.keys()))", tmp_path)
    assert r_env["ok"] is True
    assert "DEEPSEEK" not in r_env["stdout"]

    r_blk = run_python_sandbox("open('/opt/fm-cosmobot/runtime/config.toml').read()", tmp_path)
    assert r_blk["ok"] is False
    assert "Blocked" in r_blk["error"]


def test_quota_detector_avoids_qq_429_false_positive():
    assert is_quota_error('[[TOOL_CALL:{"name":"qq_like_max","arguments":{"user_id":"2433321429"}}]]') is False
    assert is_quota_error("HTTP Error 429: Too Many Requests") is True


def test_skill_forge_approval_and_hot_execution(tmp_path: Path):
    cfg = BotConfig(require_approval_for_forge=True)
    vault = CredentialVault()
    store = StateStore(tmp_path / "fmbot.db")
    forge = SkillForge(tmp_path / "skills", tmp_path / "ws")

    skill_code = '''
def run(args: dict):
    a = int(args.get("a", 0))
    b = int(args.get("b", 0))
    return {"sum": a + b}
'''
    # Simulate ReAct: turn 1 calls forge_skill -> creates pending approval -> turn 2 replies
    llm = MockLLM([
        {
            "ok": True,
            "provider": "mock",
            "content": "",
            "tool_calls": [{
                "id": "c1",
                "name": "forge_skill",
                "arguments": {
                    "name": "add_numbers",
                    "description": "Add two integers",
                    "parameters": {"type": "object", "properties": {"a": {"type": "integer"}, "b": {"type": "integer"}}},
                    "code": skill_code,
                    "test_args": {"a": 2, "b": 3},
                },
            }],
        },
        {"ok": True, "provider": "mock", "content": "已生成工具 add_numbers 并提交审批。", "tool_calls": []},
    ])
    tools = ToolRegistry(cfg, vault, store, forge)
    react = ReactEngine(cfg, vault, store, llm, tools)
    res = react.run("帮我造一个加法工具", is_owner=True, source="test")
    assert res["ok"] is True
    assert "add_numbers" in res["answer"]

    pending = store.list_approvals("pending")
    assert len(pending) == 1
    assert pending[0]["kind"] == "forge_skill"

    # Owner approves -> save_skill makes it immediately callable as a native schema tool
    dec = store.decide_approval(pending[0]["id"], True)
    p = dec["payload"]
    saved = forge.save_skill(p["name"], p["description"], p["parameters"], p["code"], test_args=p["test_args"])
    assert saved["ok"] is True

    schemas = [s["function"]["name"] for s in tools.openai_schemas(is_owner=False)]
    assert "add_numbers" in schemas
    exec_res = tools.execute("add_numbers", {"a": 17, "b": 25}, ctx={"is_owner": False})
    assert exec_res["ok"] is True
    assert json.loads(exec_res["stdout"]) == {"sum": 42}


def test_autonomy_heartbeat_triggers_due_goal_and_notifies(tmp_path: Path):
    cfg = BotConfig(autonomy_enabled=True)
    vault = CredentialVault()
    store = StateStore(tmp_path / "fmbot.db")
    forge = SkillForge(tmp_path / "skills", tmp_path / "ws")
    g = store.add_goal("巡检测试", "检查某数据状态并决定是否通知主人", interval_min=30)

    notified: list[str] = []
    llm = MockLLM([{"ok": True, "provider": "mock", "content": "NOTIFY:巡检完毕，指标正常。", "tool_calls": []}])
    tools = ToolRegistry(cfg, vault, store, forge)
    react = ReactEngine(cfg, vault, store, llm, tools)
    auto = AutonomyEngine(cfg, store, react, notify_cb=lambda m: notified.append(m))

    res = auto.tick(force=True)
    assert res["ok"] is True
    assert res["notified"] is True
    assert notified == ["巡检完毕，指标正常。"]
    updated = [x for x in store.list_goals() if x["id"] == g["id"]][0]
    assert updated["last_run_at"] > 0


def test_onebot_split_proxy_claiming(tmp_path: Path):
    from fmbot.onebot import OneBotClient, _format_onebot_msg
    cfg = BotConfig(bot_qq="3471095459", owner_ids=["2822751355"], active_users=["2822751355"], active_groups=["999999"])
    vault = CredentialVault()
    store = StateStore(tmp_path / "fmbot.db")
    forge = SkillForge(tmp_path / "skills", tmp_path / "ws")
    tools = ToolRegistry(cfg, vault, store, forge)
    react = ReactEngine(cfg, vault, store, MockLLM([]), tools)
    ob = OneBotClient(cfg, vault, react)

    assert ob.is_claimed_event({"post_type": "message", "message_type": "private", "user_id": 2822751355}) is True
    assert ob.is_claimed_event({"post_type": "message", "message_type": "private", "user_id": 11111111}) is False
    assert ob.is_claimed_event({"post_type": "message", "message_type": "group", "group_id": 999999, "user_id": 123}) is True
    assert ob.is_claimed_event({"post_type": "message", "message_type": "group", "group_id": 776227233, "user_id": 2822751355}) is False
    assert _format_onebot_msg("看图 [image] http://172.20.0.1/a.jpg") == "看图 [CQ:image,file=http://172.20.0.1/a.jpg]"


def test_persona_humanlike_formatting_and_switch(tmp_path: Path):
    from fmbot.persona import HumanlikeManager, build_persona_context, format_qq_reply, format_reply
    # QQ: strips unsupported **bold** / inline ticks, splits humanlike sentences, strips trailing 。
    chunks_hl = format_qq_reply("好的 **Fix哥**，我记住了。\n马上就去办。", is_hl=True)
    assert chunks_hl == ["好的 Fix哥，我记住了", "马上就去办"]

    chunks_std_qq = format_qq_reply("结论如下：\n\n- 第一点 **重要**\n- 第二点 `ok`", is_hl=False)
    assert len(chunks_std_qq) == 1
    assert "**" not in chunks_std_qq[0] and "`ok`" not in chunks_std_qq[0]
    assert "- 第一点 重要" in chunks_std_qq[0]

    # Matrix (mx): preserves full Markdown formatting
    chunks_mx = format_reply("结论如下：\n\n- 第一点 **重要**\n- 第二点 `ok`", is_hl=False, platform="matrix")
    assert len(chunks_mx) == 1
    assert "**重要**" in chunks_mx[0] and "`ok`" in chunks_mx[0]

    cfg_p = BotConfig(memory_dir=str(tmp_path))
    ctx_qq = build_persona_context(cfg_p, "private", "2822751355", "2822751355", "hi", False, platform="qq")
    ctx_mx = build_persona_context(cfg_p, "group", "!room:mx", "", "hi", False, platform="matrix")
    assert "避免输出无效的 `**` 加粗符号" in ctx_qq
    assert "Matrix 房间" in ctx_mx and "标准 Markdown 格式" in ctx_mx

    # Fallback reading scopes.txt
    hl_dir = tmp_path / "humanlike"
    hl_dir.mkdir(parents=True, exist_ok=True)
    (hl_dir / "scopes.txt").write_text("qq:private:2822751355\nqq:group:819641961\n", encoding="utf-8")
    cfg = BotConfig(domain_url="http://127.0.0.1:9", humanlike_dir=str(hl_dir))
    mgr = HumanlikeManager(cfg)
    assert mgr.is_enabled("private", "2822751355") is True
    assert mgr.is_enabled("group", "111111") is False


def test_migrated_ecosystem_tools_registered(tmp_path: Path):
    cfg = BotConfig()
    vault = CredentialVault()
    store = StateStore(tmp_path / "fmbot.db")
    forge = SkillForge(tmp_path / "skills", tmp_path / "ws")
    tools = ToolRegistry(cfg, vault, store, forge)
    owner_tools = {s["function"]["name"] for s in tools.openai_schemas(is_owner=True)}
    for expected in ("humanlike_mode", "qq_like_max", "qzone_publish", "qzone_read", "qzone_interact", "world_where", "world_go", "bili_hot", "bili_search", "douyin_hot", "douyin_inspect", "typing_domain", "memory_save", "forge_skill"):
        assert expected in owner_tools, f"missing {expected}"


def test_matrix_markdown_html_and_room_routing(tmp_path: Path):
    from fmbot.matrix import MatrixClient, markdown_to_matrix_html

    rendered = markdown_to_matrix_html("### 结论\n\n- **速度**: `快`\n\n```python\nprint(1 < 2)\n```")
    assert "<h3>结论</h3>" in rendered
    assert "<strong>速度</strong>" in rendered
    assert "<code>快</code>" in rendered
    assert '<pre><code class="language-python">print(1 &lt; 2)</code></pre>' in rendered

    cfg = BotConfig(
        matrix_enabled=True,
        matrix_bot_id="@fm:example.org",
        matrix_superusers=["@owner:example.org"],
        matrix_active_rooms=["!moran:example.org"],
        matrix_direct_rooms=[],
        matrix_gate_enabled=False,
    )
    vault = CredentialVault(matrix_access_token="syt_secret_token_value")
    assert "syt_secret" not in vault.redact("err syt_secret_token_value")

    store = StateStore(tmp_path / "mx.db")
    forge = SkillForge(tmp_path / "skills", tmp_path / "ws")
    tools = ToolRegistry(cfg, vault, store, forge)
    react = ReactEngine(cfg, vault, store, None, tools)  # type: ignore[arg-type]
    mx = MatrixClient(cfg, vault, react)

    # Ignore non-claimed room and self message
    assert mx._should_handle_event("!other:example.org", {"type": "m.room.message", "event_id": "$1", "sender": "@u:example.org", "content": {"msgtype": "m.text", "body": "@fm hi"}})[0] is False
    assert mx._should_handle_event("!moran:example.org", {"type": "m.room.message", "event_id": "$2", "sender": "@fm:example.org", "content": {"msgtype": "m.text", "body": "self"}})[0] is False
    # Ignore casual non-addressed chatter when gate disabled
    assert mx._should_handle_event("!moran:example.org", {"type": "m.room.message", "event_id": "$3", "sender": "@qq_123:example.org", "content": {"msgtype": "m.text", "body": "今天天气不错"}})[0] is False
    for noise in ("krkr 显卡等效讲解一下", "你签个到", "咦", "收到", "* FM，不用补充啦。"):
        assert mx._should_handle_event("!moran:example.org", {"type": "m.room.message", "event_id": f"$n_{hash(noise)}", "sender": "@qq_123:example.org", "content": {"msgtype": "m.text", "body": noise}})[0] is False
    # Trigger on explicit fm mention
    ok, body, is_owner, eid = mx._should_handle_event("!moran:example.org", {"type": "m.room.message", "event_id": "$4", "sender": "@owner:example.org", "content": {"msgtype": "m.text", "body": "fm 帮我查下词库"}})
    assert (ok, body, is_owner, eid) == (True, "fm 帮我查下词库", True, "$4") or (ok and is_owner and eid == "$4")


def test_self_improve_and_skill_upgrade(tmp_path: Path):
    cfg = BotConfig()
    vault = CredentialVault()
    store = StateStore(tmp_path / "imp.db")
    forge = SkillForge(tmp_path / "skills", tmp_path / "ws")
    tools = ToolRegistry(cfg, vault, store, forge)

    r1 = tools.execute("forge_skill", {
        "name": "ping_tool",
        "description": "v1",
        "parameters": {"type": "object", "properties": {}},
        "code": "def run(args: dict) -> str:\n    return 'v1'",
    }, {"is_owner": True, "conv_key": "t"})
    assert r1["ok"] is True

    r_up = tools.execute("improve_skill", {
        "name": "ping_tool",
        "code": "def run(args: dict) -> str:\n    return 'v2_improved'",
        "reason": "fix output value",
    }, {"is_owner": True, "conv_key": "t"})
    assert r_up["ok"] is True and r_up["skill"]["version"] == 2
    assert (tmp_path / "skills" / "ping_tool.bak.py").is_file()

    r_exec = tools.execute("ping_tool", {}, {"is_owner": True, "conv_key": "t"})
    assert r_exec["ok"] is True and "v2_improved" in r_exec["stdout"]

    refs = forge.recent_reflections(5)
    assert any("ping_tool" in item["lesson"] for item in refs)

    cleared = tools.execute("self_improve", {"action": "clear"}, {"is_owner": True})
    assert cleared == {"ok": True, "cleared": True}
    assert forge.recent_reflections(5) == []
    assert forge.get_skill("ping_tool")["version"] == 2


def test_self_improve_delete_and_clear_reflections(tmp_path: Path):
    forge = SkillForge(tmp_path / "skills", tmp_path / "ws")
    tools = ToolRegistry(BotConfig(), CredentialVault(), StateStore(tmp_path / "imp.db"), forge)
    owner = {"is_owner": True}
    schema = next(s["function"] for s in tools.openai_schemas(is_owner=True) if s["function"]["name"] == "self_improve")
    properties = schema["parameters"]["properties"]
    assert {"delete", "clear"} <= set(properties["action"]["enum"])
    assert properties["id"]["type"] == "string"

    legacy = {"id": "ref_1710000000000", "lesson": "旧版记录"}
    log = forge.workspace / "self_improvements.jsonl"
    log.write_text(json.dumps(legacy) + "\ninvalid json\n", encoding="utf-8")
    entries = [
        tools.execute("self_improve", {"action": "record", "lesson": f"经验 {i}"}, owner)["entry"]
        for i in range(13)
    ]
    assert len({entry["id"] for entry in entries}) == 13
    original = log.read_bytes()
    assert not tools.execute("self_improve", {"action": "delete"}, owner)["ok"]
    assert not tools.execute("self_improve", {"action": "delete", "id": "missing"}, owner)["ok"]
    assert not tools.execute("self_improve", {"action": "delete", "id": legacy["id"]})["ok"]
    assert not tools.execute("self_improve", {"action": "clear"})["ok"]
    assert log.read_bytes() == original

    deleted = tools.execute("self_improve", {"action": "delete", "id": legacy["id"]}, owner)
    assert deleted == {"ok": True, "deleted": True, "id": legacy["id"]}
    assert forge.recent_reflections(20) == entries
    assert b"invalid json\n" in log.read_bytes()
    assert not tools.execute("self_improve", {"action": "delete", "id": legacy["id"]}, owner)["ok"]

    for _ in range(2):
        assert tools.execute("self_improve", {"action": "clear"}, owner) == {"ok": True, "cleared": True}
        assert tools.execute("self_improve", {"action": "list"}, owner)["reflections"] == []
    fresh = tools.execute("self_improve", {"action": "record", "lesson": "清空后的经验"}, owner)
    assert forge.recent_reflections() == [fresh["entry"]]


def test_matrix_to_qq_bridge_mirror_and_echo_guard(tmp_path: Path):
    import asyncio
    from fmbot.matrix import MatrixClient

    sent_qq: list[tuple[str, dict]] = []

    class FakeOneBot:
        async def send_action(self, action: str, params: dict):
            sent_qq.append((action, params))
            return {"status": "ok"}

    cfg = BotConfig(
        bot_qq="999888777",
        matrix_enabled=True,
        matrix_bot_id="@fm:example.org",
        matrix_superusers=["@owner:example.org"],
        matrix_active_rooms=["!moran:example.org"],
        matrix_qq_bridges={"!moran:example.org": "906230999"},
    )
    vault = CredentialVault()
    store = StateStore(tmp_path / "mxq.db")
    forge = SkillForge(tmp_path / "skills", tmp_path / "ws")
    tools = ToolRegistry(cfg, vault, store, forge)
    react = ReactEngine(cfg, vault, store, None, tools)  # type: ignore[arg-type]
    mx = MatrixClient(cfg, vault, react, onebot=FakeOneBot())

    # Bridged message from bot's own QQ must be ignored to stop echo loops
    assert mx._should_handle_event("!moran:example.org", {
        "type": "m.room.message", "event_id": "$echo1",
        "sender": "@qq_999888777:pfeiwu.com",
        "content": {"msgtype": "m.text", "body": "@fm hello"},
    })[0] is False

    asyncio.run(mx._mirror_to_qq("!moran:example.org", "@qq_123456:pfeiwu.com", "结论：**正常**，状态 `ok`。", is_hl=False))
    assert len(sent_qq) == 1
    action, params = sent_qq[0]
    assert action == "send_group_msg" and params["group_id"] == 906230999
    assert params["message"].startswith("[CQ:at,qq=123456] ")
    assert "**" not in params["message"] and "`ok`" not in params["message"]

    # Owner message relay + clean owner mirror (no stiff [Matrix owner] prefix)
    sent_qq.clear()
    asyncio.run(mx._relay_owner_to_qq("!moran:example.org", "@owner:example.org", {"type": "m.room.message", "content": {"msgtype": "m.text", "body": "fm hi"}}))
    asyncio.run(mx._mirror_to_qq("!moran:example.org", "@owner:example.org", "你好 **Fix哥**", is_hl=False))
    assert sent_qq[0][1]["message"] == "😼 Fixmood：fm hi"
    assert sent_qq[1][1]["message"] == "你好 Fix哥"


def test_room_log_passive_capture_and_chat_log_tool(tmp_path: Path):
    from fmbot.matrix import MatrixClient

    mem_qq = tmp_path / "qq"
    mem_qq.mkdir(parents=True, exist_ok=True)
    (mem_qq / "sender_profiles.json").write_text(json.dumps({"2152756517": {"name": "9号"}}), encoding="utf-8")

    cfg = BotConfig(
        memory_dir=str(tmp_path),
        matrix_enabled=True,
        matrix_bot_id="@fm:example.org",
        matrix_active_rooms=["!moran:example.org"],
    )
    vault = CredentialVault()
    store = StateStore(tmp_path / "rlog.db")
    forge = SkillForge(tmp_path / "skills", tmp_path / "ws")
    tools = ToolRegistry(cfg, vault, store, forge)
    react = ReactEngine(cfg, vault, store, None, tools)  # type: ignore[arg-type]
    mx = MatrixClient(cfg, vault, react)

    # Non-trigger chatter must still be captured silently with resolved nickname
    mx._capture_room_log("!moran:example.org", {
        "type": "m.room.message",
        "event_id": "$chat1",
        "sender": "@qq_2152756517:pfeiwu.com",
        "content": {"msgtype": "m.text", "body": "2.5D 和 3D 封装说的是裸片怎么封在一起"},
    })
    sys_prompt = react._build_system_prompt(True, "group", "!moran:example.org", "@owner:example.org", "他们说的是什么", False, platform="matrix", conv_key="mx_room_!moran:example.org")
    assert "9号(2152756517): 2.5D 和 3D 封装说的是裸片怎么封在一起" in sys_prompt

    res = tools.execute("chat_log", {"limit": 10, "keyword": "2.5D"}, {"is_owner": False, "conv_key": "mx_room_!moran:example.org"})
    assert res["ok"] is True and res["count"] == 1 and "2.5D" in res["lines"][0]


def test_matrix_owner_image_relay_to_qq(tmp_path: Path):
    import asyncio, base64
    from fmbot.matrix import MatrixClient

    sent_qq: list[tuple[str, dict]] = []

    class FakeOneBot:
        async def send_action(self, action: str, params: dict):
            sent_qq.append((action, params))
            return {"status": "ok"}

    cfg = BotConfig(
        matrix_enabled=True,
        matrix_superusers=["@owner:example.org"],
        matrix_active_rooms=["!moran:example.org"],
        matrix_qq_bridges={"!moran:example.org": "906230999"},
    )
    vault = CredentialVault()
    store = StateStore(tmp_path / "img.db")
    forge = SkillForge(tmp_path / "skills", tmp_path / "ws")
    tools = ToolRegistry(cfg, vault, store, forge)
    react = ReactEngine(cfg, vault, store, None, tools)  # type: ignore[arg-type]
    mx = MatrixClient(cfg, vault, react, onebot=FakeOneBot())
    mx._download_mxc_sync = lambda mxc: b"PNG_BYTES" if mxc == "mxc://example.org/abc" else None  # type: ignore[method-assign]

    asyncio.run(mx._relay_owner_to_qq("!moran:example.org", "@owner:example.org", {
        "type": "m.room.message",
        "content": {"msgtype": "m.image", "body": "image.png", "url": "mxc://example.org/abc"},
    }))
    assert len(sent_qq) == 1
    msg = sent_qq[0][1]["message"]
    expected_b64 = base64.b64encode(b"PNG_BYTES").decode("ascii")
    assert msg == f"😼 Fixmood：[CQ:image,file=base64://{expected_b64}]"


def test_vision_model_switch_reply_and_poke(tmp_path: Path, monkeypatch):
    import asyncio
    import fmbot.config as cfg_mod
    from fmbot.llm import _sanitize_messages_for_provider
    from fmbot.onebot import OneBotClient

    monkeypatch.setattr(cfg_mod, "RUNTIME_CFG_FILE", tmp_path / "rt_cfg.json")
    import fmbot.react as react_mod
    monkeypatch.setattr(react_mod, "save_runtime_overrides", lambda upd: (tmp_path / "rt_cfg.json").write_text(json.dumps(upd), encoding="utf-8"))

    mm = [{"role": "user", "content": [{"type": "text", "text": "看图"}, {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAA"}}]}]
    assert isinstance(_sanitize_messages_for_provider(mm, "agy")[0]["content"], list)
    assert "[附带 1 张图片]" in _sanitize_messages_for_provider(mm, "deepseek")[0]["content"]

    cfg = BotConfig(bot_qq="999000111", owner_ids=["1000001"], active_groups=["2000001"], group_gate_enabled=False)
    vault = CredentialVault()
    store = StateStore(tmp_path / "full.db")
    forge = SkillForge(tmp_path / "skills", tmp_path / "ws")
    tools = ToolRegistry(cfg, vault, store, forge)
    react = ReactEngine(cfg, vault, store, None, tools)  # type: ignore[arg-type]

    # Quick model switch
    sw = react.try_quick_command("用codex", "qq_priv_1000001", True, "private", "1000001")
    assert sw and "codex" in sw and cfg.primary_provider == "codex"
    sw2 = react.try_quick_command("切gemini", "qq_priv_1000001", True, "private", "1000001")
    assert sw2 and "agy" in sw2 and cfg.primary_provider == "agy"

    # OneBot reply-to-bot trigger + image extraction + poke cooldown
    ob = OneBotClient(cfg, vault, react)
    store.record_sent("qq_group_2000001", "998877")
    ok, body, is_own, imgs = ob._should_handle({
        "post_type": "message", "message_type": "group", "group_id": 2000001, "user_id": 123456,
        "message": [
            {"type": "reply", "data": {"id": "998877"}},
            {"type": "text", "data": {"text": "帮我看下"}},
            {"type": "image", "data": {"url": "https://example.com/a.jpg"}},
        ],
    })
    assert ok and body == "帮我看下" and not is_own and imgs == ["https://example.com/a.jpg"]

    sent: list[dict] = []
    async def _fake_send(action, params, timeout_s=15.0):
        sent.append({"action": action, "params": params})
        return {"status": "ok"}
    ob.send_action = _fake_send  # type: ignore[method-assign]
    asyncio.run(ob._handle_poke({"post_type": "notice", "sub_type": "poke", "group_id": 2000001, "user_id": 123456, "target_id": 999000111}))
    asyncio.run(ob._handle_poke({"post_type": "notice", "sub_type": "poke", "group_id": 2000001, "user_id": 123456, "target_id": 999000111}))
    assert len(sent) == 1 and sent[0]["action"] == "send_group_msg"


def test_remaining_tools_typst_fish_memes_sendfile_and_typing(tmp_path: Path):
    from fmbot.config import WORKSPACE_DIR
    from fmbot.media_bridge import pick_meme_bytes, render_typst_png

    # 1. Typst renders real PNG bytes cleanly with Chinese text (when typst package is installed)
    import importlib.util
    if importlib.util.find_spec("typst") is not None:
        png_bytes = render_typst_png("= 标题\nhello $x^2 + y^2 = z^2$")
        assert png_bytes[:8] == b"\x89PNG\r\n\x1a\n"

    # 2. All new tools are registered in ToolRegistry
    cfg = BotConfig()
    vault = CredentialVault(fish_api_key="fish_secret_key_123456")
    assert "fish_secret" not in vault.redact("err fish_secret_key_123456")
    store = StateStore(tmp_path / "rem.db")
    forge = SkillForge(tmp_path / "skills", tmp_path / "ws")
    tools = ToolRegistry(cfg, vault, store, forge)
    names = {s["function"]["name"] for s in tools.openai_schemas(is_owner=True)}
    for exp in ("audio_generate", "typst_render", "meme_pick", "send_file", "qq_group_members", "qq_member_info", "relay_message", "typing_domain", "chat_log"):
        assert exp in names, f"missing {exp}"

    # 3. send_file rejects reading outside WORKSPACE_DIR
    bad = tools.execute("send_file", {"path": "../runtime/config.json"}, {"is_owner": True, "chat_kind": "private", "chat_id": "100001"})
    assert bad["ok"] is False

    # 4. pick_meme_bytes handles missing/empty safely and matches real sample
    mf = tmp_path / "memes.json"
    mf.write_text("[]", encoding="utf-8")
    assert pick_meme_bytes(BotConfig(memes_file=str(mf)))["ok"] is False


def test_full_history_chat_search(tmp_path: Path):
    cfg = BotConfig()
    vault = CredentialVault()
    store = StateStore(tmp_path / "hist.db")
    forge = SkillForge(tmp_path / "skills", tmp_path / "ws")
    tools = ToolRegistry(cfg, vault, store, forge)

    store.add_room_log("qq_group_1001", "111", "张三", "今天魔然真好用")
    store.add_room_log("qq_group_1002", "222", "李四", "魔然确实丝滑")

    r_local = tools.execute("chat_search", {"keyword": "魔然"}, {"is_owner": False, "conv_key": "qq_group_1001"})
    assert r_local["ok"] is True and r_local["total_matches"] == 1

    r_all = tools.execute("chat_search", {"keyword": "魔然", "scope": "all"}, {"is_owner": True, "conv_key": "qq_group_1001"})
    assert r_all["ok"] is True and r_all["total_matches"] == 2



def test_admin_queries_and_model_switch(tmp_path):
    from fmbot.admin_queries import AdminQueryService

    store = StateStore(tmp_path / "admin.db")
    store.add_room_log("qq_group_1001", "20001", "Alice", "hello world")
    store.add_room_log("qq_group_1001", "FM", "FM", "hi alice")
    store.record_trace("qq", "qq_group_1001", "ping", [{"tool": "chat_search", "ok": True, "preview": "ok"}], "pong", "agy", 420)

    aq = AdminQueryService(store)
    ov = aq.overview_stats()
    assert ov["messages"] == 2
    assert ov["bot_messages"] == 1

    msgs = aq.query_messages(q="hello", chat="1001", days=7)
    assert msgs["total"] == 1
    assert msgs["rows"][0]["sender_username"] == "Alice"

    an = aq.analytics_messages(days=7)
    assert an["totals"]["messages"] == 2
    assert an["source"] == "fmbot:room_logs"

    lat = aq.analytics_latency(days=7)
    assert lat["count"] == 1
    assert lat["ms"]["p50"] == 420.0

    tools = aq.tools_stats_and_audit(days=7)
    assert tools["total_calls"] == 1
    assert tools["stats_rows"][0]["tool"] == "chat_search"



def test_matrix_qq_bridged_owner_identity_at_fm_and_no_owner_at(tmp_path):
    import asyncio, time
    from fmbot.llm import LLMRouter
    from fmbot.tools import ToolRegistry
    from fmbot.react import ReactEngine
    from fmbot.matrix import MatrixClient
    cfg = BotConfig(
        owner_ids=["10001"],
        matrix_enabled=True,
        matrix_user="@fm:example.org",
        matrix_bot_id="@fm:example.org",
        matrix_superusers=["@owner:example.org"],
        matrix_active_rooms=["!room:example.org"],
        matrix_qq_bridges={"!room:example.org": "90001"},
        memory_dir=str(tmp_path / "mem"),
        humanlike_dir=str(tmp_path / "hl"),
    )
    vault = CredentialVault()
    store = StateStore(tmp_path / "test.db")
    llm = LLMRouter(cfg, vault)
    forge = SkillForge(tmp_path / "skills", tmp_path / "ws")
    tools = ToolRegistry(cfg, vault, store, forge)
    react = ReactEngine(cfg, vault, store, llm, tools)
    sent_qq = []

    class DummyOneBot:
        async def send_action(self, action, params):
            sent_qq.append((action, params))
            return {"status": "ok"}

    mx = MatrixClient(cfg, vault, react, onebot=DummyOneBot())
    evt = {
        "type": "m.room.message",
        "event_id": "$evt_atfm",
        "sender": "@qq_10001:pfeiwu.com",
        "origin_server_ts": int(time.time() * 1000),
        "content": {"msgtype": "m.text", "body": "@FM GitHub上找elbot这个项目"},
    }
    ok, txt, is_owner, _ = mx._should_handle_event("!room:example.org", evt)
    assert ok is True
    assert not mx._is_owner_sender("@qq_10001:other.example")
    assert is_owner is True
    assert txt == "GitHub上找elbot这个项目"

    # Prompt states owner identity explicitly
    sys_prompt = react._build_system_prompt(True, "group", "!room:example.org", "@qq_10001:pfeiwu.com", txt, False, platform="matrix", sender_name="主人 Fixmood(Fix哥)")
    assert "主人 Fix哥" in sys_prompt

    # Mirror to QQ does NOT prepend [CQ:at,...] for bridged owner
    asyncio.run(mx._mirror_to_qq("!room:example.org", "@qq_10001:pfeiwu.com", "好的，我帮你去 GitHub 找找", False))
    assert len(sent_qq) == 1
    assert "[CQ:at," not in sent_qq[0][1]["message"]



def test_cjk_nospace_fm_trigger_and_bridged_onebot_priority(tmp_path):
    import time
    from fmbot.llm import LLMRouter
    from fmbot.matrix import MatrixClient
    from fmbot.onebot import OneBotClient
    from fmbot.react import ReactEngine
    from fmbot.tools import ToolRegistry

    cfg = BotConfig(
        bot_qq="999000111",
        owner_ids=["10001"],
        onebot_enabled=True,
        active_groups=["90001"],
        matrix_enabled=True,
        matrix_bot_id="@fm:example.org",
        matrix_superusers=["@owner:example.org"],
        matrix_active_rooms=["!room:example.org"],
        matrix_qq_bridges={"!room:example.org": "90001"},
        memory_dir=str(tmp_path / "mem"),
        humanlike_dir=str(tmp_path / "hl"),
        group_gate_enabled=False,
    )
    vault = CredentialVault()
    store = StateStore(tmp_path / "test.db")
    llm = LLMRouter(cfg, vault)
    forge = SkillForge(tmp_path / "skills", tmp_path / "ws")
    tools = ToolRegistry(cfg, vault, store, forge)
    react = ReactEngine(cfg, vault, store, llm, tools)
    ob = OneBotClient(cfg, vault, react)
    mx = MatrixClient(cfg, vault, react, onebot=ob)

    # CJK without space triggers, ASCII word ffmpeg does NOT
    ok1, body1, is_own1, _ = ob._should_handle({
        "post_type": "message", "message_type": "group", "group_id": 90001, "user_id": 20002,
        "message": [{"type": "text", "data": {"text": "fm是什么模型"}}],
    })
    assert ok1 is True and body1 == "是什么模型" and is_own1 is False

    ok2, _, _, _ = ob._should_handle({
        "post_type": "message", "message_type": "group", "group_id": 90001, "user_id": 20002,
        "message": [{"type": "text", "data": {"text": "ffmpeg怎么压制"}}],
    })
    assert ok2 is False

    # Bridged @qq_... events in Matrix yield to OneBot when group is in active_groups (prevents double reply & bridge dependency)
    mx_qq_ok, _, _, _ = mx._should_handle_event("!room:example.org", {
        "type": "m.room.message",
        "event_id": "$qqshadow1",
        "sender": "@qq_10001:pfeiwu.com",
        "origin_server_ts": int(time.time() * 1000),
        "content": {"msgtype": "m.text", "body": "fm 对比一下"},
    })
    assert mx_qq_ok is False

    # Native Matrix owner message still triggers Matrix directly
    mx_own_ok, mx_txt, mx_is_own, _ = mx._should_handle_event("!room:example.org", {
        "type": "m.room.message",
        "event_id": "$mxowner1",
        "sender": "@owner:example.org",
        "origin_server_ts": int(time.time() * 1000),
        "content": {"msgtype": "m.text", "body": "fm是什么模型"},
    })
    assert mx_own_ok is True and mx_is_own is True and mx_txt == "是什么模型"



def test_gemini_native_personality_and_paragraph_splitting(tmp_path):
    from fmbot.persona import build_persona_context, format_qq_reply, format_reply

    # 1. Standard mode preserves blank-line spacing & Gemini tone without checklist template
    ctx = build_persona_context(BotConfig(memory_dir=str(tmp_path)), "group", "90001", "10001", "在吗", False, platform="qq")
    assert "自然模式（仅风格，不代表底层模型）" in ctx
    assert "空行" in ctx and "1." in ctx
    assert "短横线分条清晰列出" not in ctx

    # 2. Moderate multi-paragraph QQ reply stays in ONE spacious bubble (no spam) with blank lines intact
    msg = (
        "### 总结对比\n"
        "这两个项目其实路线完全不一样，fmbot 更偏向有后台和自造工具的完整数字生命。\n\n\n"
        "而 elbot 走的是 Go 极致轻量极简路线，几乎零内存开销，适合单纯挂机转发。\n\n"
        "```bash\nfmbot --run\n\n# second line inside code\n```"
    )
    qq_chunks = format_qq_reply(msg, is_hl=False)
    assert len(qq_chunks) == 1
    assert "###" not in qq_chunks[0]
    assert "\n\n而 elbot" in qq_chunks[0]
    assert "\n\n\n" not in qq_chunks[0]
    assert "# second line inside code" in qq_chunks[0]

    # 3. Extra-long QQ reply (>550 chars) splits into at most 2 clean bubbles
    long_msg = ("1. 正经干活：" + "这是一些详细说明文本。" * 35) + "\n\n" + ("2. 创作与多媒体：" + "这里继续补充另外的实用功能介绍。" * 35)
    long_chunks = format_qq_reply(long_msg, is_hl=False)
    assert len(long_chunks) == 2

    # 4. Matrix keeps single Markdown block under 1600 chars
    mx_chunks = format_reply(msg, is_hl=False, platform="matrix")
    assert len(mx_chunks) == 1 and "### 总结对比" in mx_chunks[0]



def test_long_reply_and_multi_image_collapse_to_forward(tmp_path):
    import asyncio
    from fmbot.llm import LLMRouter
    from fmbot.onebot import OneBotClient
    from fmbot.react import ReactEngine
    from fmbot.tools import ToolRegistry

    cfg = BotConfig(bot_qq="999000111", owner_ids=["10001"], active_groups=["90001"])
    vault = CredentialVault()
    store = StateStore(tmp_path / "fwd.db")
    llm = LLMRouter(cfg, vault)
    forge = SkillForge(tmp_path / "skills", tmp_path / "ws")
    tools = ToolRegistry(cfg, vault, store, forge)
    react = ReactEngine(cfg, vault, store, llm, tools)
    ob = OneBotClient(cfg, vault, react)

    sent: list[tuple[str, dict]] = []
    fail_forward = {"on": False}

    async def fake_send(action, params, timeout_s=15.0):
        sent.append((action, params))
        if fail_forward["on"] and "forward" in action:
            return {"status": "failed", "retcode": 100}
        return {"status": "ok", "data": {"message_id": "mid_123"}}

    ob.send_action = fake_send  # type: ignore[method-assign]

    # 1. Short bursts do NOT collapse
    asyncio.run(ob._send_reply_chunks("group", 90001, ["在呢", "刚摸完鱼"]))
    assert [a for a, _ in sent] == ["send_group_msg", "send_group_msg"]

    # 2. Long task output (>700 chars) collapses into 1 send_group_forward_msg card
    sent.clear()
    long_txt = "1. 第一阶段排查完成\n\n" + ("详细日志与对比说明内容。" * 65)
    asyncio.run(ob._send_reply_chunks("group", 90001, [long_txt]))
    assert len(sent) == 1 and sent[0][0] == "send_group_forward_msg"
    node = sent[0][1]["messages"][0]
    assert node["type"] == "node" and node["data"]["name"] == "FM"

    # 3. 2+ images + text collapses into 1 forward card with text + image segments
    sent.clear()
    multi_img = "我现在在这边兜风呢\n[CQ:image,file=https://example.com/1.jpg]\n[CQ:image,file=https://example.com/2.jpg]"
    asyncio.run(ob._send_reply_chunks("private", 10001, [multi_img]))
    assert len(sent) == 1 and sent[0][0] == "send_private_forward_msg"
    segs = sent[0][1]["messages"][0]["data"]["content"]
    assert [s["type"] for s in segs] == ["text", "image", "image"]

    # 4. Graceful fallback to normal message if forward API fails
    sent.clear()
    fail_forward["on"] = True
    asyncio.run(ob._send_reply_chunks("group", 90001, [long_txt]))
    assert [a for a, _ in sent] == ["send_group_forward_msg", "send_group_msg"]



def test_quoted_message_images_and_sender_knowledge_base(tmp_path):
    import asyncio
    import fmbot.onebot as ob_mod
    from fmbot.llm import LLMRouter
    from fmbot.onebot import OneBotClient
    from fmbot.persona import build_persona_context
    from fmbot.react import ReactEngine
    from fmbot.tools import ToolRegistry

    mem_dir = tmp_path / "mem"
    cfg = BotConfig(bot_qq="999000111", owner_ids=["10001"], active_groups=["90001"], memory_dir=str(mem_dir))
    vault = CredentialVault()
    store = StateStore(tmp_path / "qk.db")
    llm = LLMRouter(cfg, vault)
    forge = SkillForge(tmp_path / "skills", tmp_path / "ws")
    tools = ToolRegistry(cfg, vault, store, forge)
    react = ReactEngine(cfg, vault, store, llm, tools)
    ob = OneBotClient(cfg, vault, react)

    # 1. Non-owner CAN read & save to their isolated sender_memory / memory_save without touching global/other files
    non_owner_tools = {s["function"]["name"] for s in tools.openai_schemas(is_owner=False)}
    assert "sender_memory" in non_owner_tools and "memory_save" in non_owner_tools

    r1 = tools.execute("sender_memory", {"action": "append", "content": "自然码拆字笔记：双拼先看声母"}, {"is_owner": False, "sender_id": "20002"})
    assert r1["ok"] is True and r1["sender_id"] == "20002"
    r2 = tools.execute("memory_save", {"topic": "快捷键", "content": "Ctrl+Shift+R 强刷"}, {"is_owner": False, "sender_id": "20002"})
    assert r2["ok"] is True
    assert not (mem_dir / "self" / "fmbot_快捷键.md").exists()

    ctx = build_persona_context(cfg, "group", "90001", "20002", "查下我的笔记", False)
    assert "自然码拆字笔记" in ctx and "Ctrl+Shift+R" in ctx

    # 2. Quoted message fetches text + images via get_msg and forwards both into react.run
    captured = {}

    async def fake_send(action, params, timeout_s=15.0):
        if action == "get_msg":
            return {
                "status": "ok",
                "data": {
                    "sender": {"nickname": "滑顺吐司", "user_id": 30003},
                    "message": "这是两张评测长图[CQ:image,file=first.jpg,url=https://example.com/q1.png]"
                               "[CQ:image,file=second.jpg]",
                },
            }
        if action == "get_image":
            assert params == {"file": "second.jpg"}
            return {"status": "ok", "data": {"url": "https://example.com/q2.png"}}
        return {"status": "ok", "data": {"message_id": "out_1"}}

    def unexpected_steer(*args, **kwargs):
        raise AssertionError("quoted messages must fetch attachments before dispatch")

    store.steer_agent = unexpected_steer
    ob.send_action = fake_send  # type: ignore[method-assign]
    orig_dl = ob_mod._download_image_data_uri
    ob_mod._download_image_data_uri = lambda u: f"data:image/png;base64,FAKE_{u[-6:]}"
    orig_run = react.run
    def fake_run(prompt, **kw):
        captured["prompt"] = prompt
        captured["images"] = kw.get("image_urls")
        return {"ok": True, "answer": "收到，总结完毕。", "humanlike": False}
    # capture positional args accurately by wrapping
    def wrap_run(*args, **kwargs):
        captured["prompt"] = args[0]
        captured["images"] = args[13] if len(args) > 13 else kwargs.get("image_urls")
        return {"ok": True, "answer": "收到，总结完毕。", "humanlike": False}
    react.run = wrap_run  # type: ignore[method-assign]
    try:
        evt = {
            "post_type": "message",
            "message_type": "group",
            "group_id": 90001,
            "user_id": 20002,
            "sender": {"nickname": "阿亮"},
            "message": [
                {"type": "reply", "data": {"id": "777888"}},
                {"type": "text", "data": {"text": "fm 100字概括一下"}},
            ],
        }
        ok, body, is_own, imgs = ob._should_handle(evt)
        assert ok is True and body == "100字概括一下" and evt.get("_fm_reply_id") == "777888"
        asyncio.run(ob._dispatch(evt, body, is_own, imgs))
        assert "[引用 滑顺吐司 的消息（附带 2 张图片）：这是两张评测长图]" in captured["prompt"]
        assert len(captured["images"]) == 2
    finally:
        ob_mod._download_image_data_uri = orig_dl
        react.run = orig_run


def test_builtin_skills_catalog_complete(tmp_path):
    from fmbot.config import BotConfig, CredentialVault
    from fmbot.skill_forge import SkillForge
    from fmbot.store import StateStore
    from fmbot.tools import ToolRegistry

    cfg = BotConfig()
    tr = ToolRegistry(
        cfg,
        CredentialVault(tmp_path / "vault.json"),
        StateStore(tmp_path / "fmbot.db"),
        SkillForge(tmp_path / "skills", tmp_path / "workspace"),
    )
    items = tr.builtin_skills()
    names = {it["name"]: it for it in items}
    assert len(items) >= 35
    assert names["web_search"]["category"] == "联网与检索"
    assert names["forge_skill"]["owner_only"] is True
    assert names["sender_memory"]["owner_only"] is False


def test_react_preserves_four_quoted_images(tmp_path):
    from fmbot.config import BotConfig, CredentialVault
    from fmbot.react import ReactEngine
    from fmbot.skill_forge import SkillForge
    from fmbot.store import StateStore
    from fmbot.tools import ToolRegistry

    captured = []

    class DummyLLM:
        def chat(self, messages, tools=None, tier="smart", timeout_s=75.0, profile=None):
            captured.append(messages)
            return {"ok": True, "provider": "agy:test", "content": "看清全部4张图了", "tool_calls": []}

    cfg = BotConfig()
    vault = CredentialVault()
    store = StateStore(tmp_path / "fmbot.db")
    tools = ToolRegistry(cfg, vault, store, SkillForge(tmp_path / "sk", tmp_path / "ws"))
    engine = ReactEngine(cfg, vault, store, DummyLLM(), tools)
    imgs = [f"data:image/png;base64,AAA{i}" for i in range(5)]
    res = engine.run("总结这4张图", conv_key="qq_group_1", image_urls=imgs)
    assert res["answer"] == "看清全部4张图了"
    user_parts = captured[0][-1]["content"]
    img_parts = [p for p in user_parts if isinstance(p, dict) and p.get("type") == "image_url"]
    assert len(img_parts) == 4


def test_humanlike_persona_md_loaded_only_when_enabled(tmp_path):
    from fmbot.config import BotConfig
    from fmbot.persona import build_persona_context

    mem = tmp_path / "memory"
    (mem / "qq" / "group_persona").mkdir(parents=True)
    (mem / "qq" / "humanlike_persona").mkdir(parents=True)
    (mem / "qq" / "group_persona" / "_default.md").write_text("群聊偏甜基础人设", encoding="utf-8")
    (mem / "qq" / "humanlike_persona" / "_default.md").write_text("拟人偏甜语气示范_UNIQUE", encoding="utf-8")

    cfg = BotConfig(memory_dir=str(mem))
    ctx_off = build_persona_context(cfg, "group", "1001", "2002", "hello", is_hl=False, platform="qq")
    assert "群聊偏甜基础人设" in ctx_off
    assert "拟人偏甜语气示范_UNIQUE" not in ctx_off

    ctx_on = build_persona_context(cfg, "group", "1001", "2002", "hello", is_hl=True, platform="qq")
    assert "拟人偏甜语气示范_UNIQUE" in ctx_on
    assert "meme_pick" in ctx_on


def test_code_agent_workspaces_and_approval_flow(tmp_path):
    from pathlib import Path
    from fmbot.code_agent import CodeProjectManager, is_safe_project_path, parse_agy_json, parse_codex_jsonl
    from fmbot.config import BotConfig, CredentialVault
    from fmbot.llm import LLMRouter
    from fmbot.react import ReactEngine
    from fmbot.skill_forge import SkillForge
    from fmbot.store import StateStore
    from fmbot.tools import ToolRegistry

    root = tmp_path / "projects"
    cfg = BotConfig()
    store = StateStore(tmp_path / "fmbot.db")
    cm = CodeProjectManager(cfg, store, projects_root=root)

    # 1. 安全边界拦截非白名单系统目录
    assert is_safe_project_path(Path("/etc"), root) is False
    assert is_safe_project_path(root, root) is False
    reg_bad = cm.manage("register", name="etc", path="/etc")
    assert reg_bad["ok"] is False

    # 2. 创建并自动 git init 新项目
    cr = cm.manage("create", name="calc_app")
    assert cr["ok"] is True and cr["active_project"] == "calc_app"
    assert (root / "calc_app" / ".git").is_dir()

    # 3. 校验 Codex JSONL 与 Agy JSON 解析
    tid, ans, err = parse_codex_jsonl(
        '{"type":"thread.started","thread_id":"th_abc123"}\n'
        '{"type":"item.completed","item":{"type":"agent_message","text":"已新增 add(a, b) 并跑通单测"}}'
    )
    assert tid == "th_abc123" and "add(a, b)" in ans and err == ""
    cid, a_ans, a_err = parse_agy_json('{"conversation_id":"cv_999","status":"SUCCESS","response":"Gemini 审核完毕"}')
    assert cid == "cv_999" and "审核完毕" in a_ans and a_err == ""

    # 4. 高危 push 进审批 + QQ 快捷 /approve 与 /project 指令验证
    tools = ToolRegistry(cfg, CredentialVault(), store, SkillForge(tmp_path / "sk", tmp_path / "ws"))
    tools.coder = cm
    engine = ReactEngine(cfg, CredentialVault(), store, LLMRouter(cfg, CredentialVault()), tools)
    assert "/project" in (engine.try_quick_command("/project", "qq_priv_1", True, "private", "1") or "")
    push_res = cm.git_op("push", project="calc_app", branch="main", conv_key="qq_priv_1")
    assert push_res["pending_approval"] is True
    aid = push_res["approval_id"]
    listed = engine.try_quick_command("/approval", "qq_priv_1", True, "private", "1")
    assert aid in (listed or "")
    rejected = engine.try_quick_command(f"/reject {aid}", "qq_priv_1", True, "private", "1")
    assert "已拒绝" in (rejected or "")

    # 5. 非主人无法调用云端工程工具
    deny = tools.execute("code_exec", {"prompt": "hi"}, ctx={"is_owner": False})
    assert deny["ok"] is False and "owner" in deny["error"]


@pytest.mark.parametrize("configured_home", [None, "", "/custom/agy-home"])
def test_code_exec_passes_home_to_agy(tmp_path, monkeypatch, configured_home):
    from fmbot import code_agent

    cfg = BotConfig()
    store = StateStore(tmp_path / "fmbot.db")
    tools = ToolRegistry(cfg, CredentialVault(), store, SkillForge(tmp_path / "skills", tmp_path / "workspace"))
    tools.coder = code_agent.CodeProjectManager(cfg, store, projects_root=tmp_path / "projects")
    assert tools.coder.manage("create", name="test-project")["ok"]

    fake_agy = tmp_path / "agy"
    fake_agy.write_text(
        f"#!{sys.executable}\n"
        "import json, os\n"
        "home = os.environ.get('HOME')\n"
        "if not home:\n"
        "    raise SystemExit('Failed to start: $HOME is not defined')\n"
        "print(json.dumps({'status': 'SUCCESS', 'response': home}))\n",
        encoding="utf-8",
    )
    fake_agy.chmod(0o755)
    monkeypatch.setattr(code_agent, "AGY_BIN", str(fake_agy))
    if configured_home is None:
        monkeypatch.delenv("HOME", raising=False)
    else:
        monkeypatch.setenv("HOME", configured_home)

    result = tools.execute("code_exec", {"prompt": "check HOME", "engine": "agy"}, ctx={"is_owner": True})

    assert result["ok"], result
    assert result["reply"] == (configured_home or pwd.getpwuid(os.geteuid()).pw_dir)
    assert os.environ.get("HOME") == configured_home


def test_unaddressed_group_like_and_qzone_retry(tmp_path):
    import asyncio
    from fmbot.config import BotConfig, CredentialVault
    from fmbot.llm import LLMRouter
    from fmbot.onebot import OneBotClient, _is_pure_like_request
    from fmbot.react import ReactEngine
    from fmbot.skill_forge import SkillForge
    from fmbot.store import StateStore
    from fmbot.tools import ToolRegistry

    # 1. 识别求赞短语，同时放行普通文字
    assert _is_pure_like_request("赞我") is True
    assert _is_pure_like_request("帮我点个赞！") is True
    assert _is_pure_like_request("赞") is False
    assert _is_pure_like_request("今天天气真不错大家点个赞") is False

    cfg = BotConfig(active_groups=["906230260"], owner_ids=["2822751355"], bot_qq="3471095459")
    store = StateStore(tmp_path / "fmbot.db")
    tools = ToolRegistry(cfg, CredentialVault(), store, SkillForge(tmp_path / "sk", tmp_path / "ws"))
    sent_actions = []
    qzone_attempts = {"n": 0}

    def fake_onebot(action, params):
        sent_actions.append((action, params))
        if action == "get_friend_list":
            return {"status": "ok", "retcode": 0, "data": []}
        if action == "send_like":
            return {"status": "ok", "retcode": 0}
        if action == "get_qzone_msg_list":
            qzone_attempts["n"] += 1
            if qzone_attempts["n"] == 1:
                return {"status": "failed", "retcode": -3000, "message": "请先登录空间"}
            return {"status": "ok", "retcode": 0, "data": {"total": 1, "msglist": [{"tid": "t1"}]}}
        return {"status": "ok", "retcode": 0}

    tools.ws_action = fake_onebot
    # Qzone -3000 自动重试一次并成功
    qz = tools.execute("qzone_read", {"mode": "msg_list", "limit": 1}, ctx={"is_owner": False})
    assert qz["status"] == "ok" and qzone_attempts["n"] == 2

    # 群友不 @FM 只发「赞我」即可直通秒赞
    ob = OneBotClient(cfg, CredentialVault(), ReactEngine(cfg, CredentialVault(), store, LLMRouter(cfg, CredentialVault()), tools))
    replied = []

    async def fake_send_chunks(mtype, tid, chunks):
        replied.append((mtype, tid, chunks))

    ob._send_reply_chunks = fake_send_chunks  # type: ignore[method-assign]
    evt = {"post_type": "message", "message_type": "group", "group_id": 906230260, "user_id": 1234567, "sender": {"nickname": "路人"}, "raw_message": "赞我", "message": "赞我"}
    ok, txt, _, _ = ob._should_handle(evt)
    assert ok is True and evt["_fm_like_target"] == "1234567"
    asyncio.run(ob._dispatch(evt, txt, False, []))
    like_calls = [p for act, p in sent_actions if act == "send_like"]
    assert {p["user_id"] for p in like_calls} == {1234567}
    assert sum(int(p["times"]) for p in like_calls) == 50
    assert any("50 个名片赞" in c for _, _, ch in replied for c in ch)

    # 成功回复不占用已点满提示限频：同人立刻再发先得到已点满提示，
    # 之后 10 分钟内重复才限频不刷屏；已点满名单落盘。
    assert "1234567" in store.get_kv(
        "card_like_daily:" + __import__("datetime").datetime.now(
            __import__("datetime").timezone(__import__("datetime").timedelta(hours=8))).strftime("%Y-%m-%d"))
    replied.clear()
    evt2 = dict(evt)
    ok2, txt2, _, _ = ob._should_handle(evt2)
    assert ok2 is True
    asyncio.run(ob._dispatch(evt2, txt2, False, []))
    assert any("今天已经给你点满啦" in c for _, _, ch in replied for c in ch)
    replied.clear()
    evt3 = dict(evt)
    ok3, txt3, _, _ = ob._should_handle(evt3)
    assert ok3 is True
    asyncio.run(ob._dispatch(evt3, txt3, False, []))
    assert replied == []
    assert [p for act, p in sent_actions if act == "send_like"] == like_calls


def test_group_card_like_targets(tmp_path, monkeypatch, capsys):
    import asyncio
    from fmbot import onebot

    cfg = BotConfig(active_groups=["90001"], bot_qq="10000", group_gate_enabled=False)
    vault = CredentialVault()
    store = StateStore(tmp_path / "fmbot.db")
    tools = ToolRegistry(cfg, vault, store, SkillForge(tmp_path / "skills", tmp_path / "ws"))
    client = onebot.OneBotClient(cfg, vault, ReactEngine(cfg, vault, store, None, tools))
    monkeypatch.setattr(onebot, "report_domain_event", lambda *args: None)
    likes = []
    callers = []
    replies = []
    name_queries = []

    def fake_onebot(action, params):
        if action == "get_friend_list":
            return {"status": "ok", "data": [{"user_id": 30001}]}
        assert action == "send_like"
        likes.append((params["user_id"], params["times"]))
        if params["user_id"] == 30004:
            return {"status": "failed", "retcode": 100, "message": "点赞失败"}
        return {"status": "ok", "retcode": 0}

    execute = tools.execute

    def capture_execute(name, args, ctx):
        assert name == "qq_like_max"
        callers.append(ctx["sender_id"])
        return execute(name, args, ctx)

    async def capture_reply(kind, chat_id, chunks):
        assert (kind, chat_id) == ("group", 90001)
        replies.extend(chunks)

    async def fake_group_member_info(action, params, timeout_s):
        assert action == "get_group_member_info"
        assert params["group_id"] == 90001
        uid = params["user_id"]
        name_queries.append(uid)
        if uid == 30001:
            return {"status": "ok", "data": {"card": " 群名片 ", "nickname": "备用昵称"}}
        if uid == 30002:
            return {"status": "ok", "data": {"card": " ", "nickname": " 群友昵称 "}}
        if uid == 30005:
            return {"status": "ok", "data": {"card": "", "nickname": " "}}
        assert uid == 30004
        return {"status": "failed"}

    tools.ws_action = fake_onebot
    monkeypatch.setattr(tools, "execute", capture_execute)
    monkeypatch.setattr(client, "_send_reply_chunks", capture_reply)
    monkeypatch.setattr(client, "send_action", fake_group_member_info)

    def route(raw_message, message=None, *, group_id=90001, user_id=20001):
        event = {
            "post_type": "message", "message_type": "group", "group_id": group_id,
            "user_id": user_id, "raw_message": raw_message, "message": message,
            "sender": {"nickname": "发起者"},
        }
        accepted, text, is_owner, images = client._should_handle(event)
        return event, accepted, text, is_owner, images

    async def send(raw_message, message=None, **context):
        event, accepted, text, is_owner, images = route(raw_message, message, **context)
        assert accepted and event.get("_fm_like_target"), event
        await client._dispatch(event, text, is_owner, images)

    async def exercise():
        text_segments = [{"type": "text", "data": {"text": "赞"}}]
        await send("赞[CQ:at,qq=30001]", text_segments)
        assert likes == [(30001, 10)]
        assert replies[-1] == "好哒，已帮 群名片 把今天的 10 个名片赞点满啦～"

        segments = [
            {"type": "at", "data": {"qq": 10000}},
            {"type": "text", "data": {"text": " 点赞 "}},
            {"type": "at", "data": {"qq": "30002"}},
        ]
        # The gateway's raw text may omit the structured @ segments.
        await send("点赞", segments)
        assert likes[1:] == [(30002, 10)] * 5
        assert replies[-1] == "好哒，已帮 群友昵称 把今天的 50 个名片赞点满啦～"

        await send("[CQ:at,qq=10000] 赞", text_segments, user_id=20001)
        assert likes[6:] == [(20001, 10)] * 5
        assert "发起者" in replies[-1]
        await send("点赞", user_id=20002)
        assert likes[11:] == [(20002, 10)] * 5

        previous = likes.copy()
        # 成功点赞由 20001 发起，换 20003 问同一已点满对象不能被限频吞掉。
        await send("赞 [CQ:at,qq=30001]", user_id=20003)
        assert likes == previous
        assert replies[-1] == "今天已经帮 群名片 点满啦，明天再来～"
        # 同一发送者短时间内重复才限频。
        reply_count = len(replies)
        await send("赞 [CQ:at,qq=30001]", user_id=20003)
        assert likes == previous and len(replies) == reply_count
        await send("[CQ:at,qq=10000] 赞 [CQ:at,qq=30001]", user_id=20003)
        assert likes == previous and "群名片" in replies[-1]
        # 限频窗口过后，无 @ 再次求赞已点满对象也要明确回复，不沉默
        client._like_notice_at.clear()
        await send("赞 [CQ:at,qq=30001]", user_id=20003)
        assert likes == previous and replies[-1] == "今天已经帮 群名片 点满啦，明天再来～"
        assert callers == ["20001", "20001", "20001", "20002"]

        reply_count = len(replies)
        client._liking.add("30003")
        await send("赞[CQ:at,qq=30003]", text_segments)
        assert likes == previous and len(replies) == reply_count
        # 接口返回 0（已点满/没开陌生人点赞）无 @ 也要回复，不沉默
        await send("赞[CQ:at,qq=30004]", text_segments)
        assert likes == previous + [(30004, 10), (30004, 1)]
        assert "没点上" in replies[-1] and "QQ 30004" in replies[-1]
        # 同一发送者短时间内重复触发限频：不重复调接口、不刷屏
        reply_count = len(replies)
        await send("赞[CQ:at,qq=30004]", text_segments)
        assert likes == previous + [(30004, 10), (30004, 1)] and len(replies) == reply_count
        # 换发送者问同一对象不受前一人失败限频影响。
        await send("赞[CQ:at,qq=30004]", text_segments, user_id=20004)
        assert likes == previous + [(30004, 10), (30004, 1)] * 2
        assert "没点上" in replies[-1] and "QQ 30004" in replies[-1]
        await send("[CQ:at,qq=10000] 赞[CQ:at,qq=30004]")
        assert likes == previous + [(30004, 10), (30004, 1)] * 3
        assert replies[-1] == "给 QQ 30004 点名片赞失败了：点赞失败"
        await send("赞[CQ:at,qq=30005]")
        assert replies[-1] == "好哒，已帮 QQ 30005 把今天的 50 个名片赞点满啦～"
        assert name_queries == [30001, 30002, 30001, 30001, 30001, 30004, 30004, 30004, 30005]

    for text in (
        "赞", "这首歌真赞 [CQ:at,qq=30001]", "赞 [CQ:at,qq=all]",
        "赞 [CQ:at,qq=0]", "点赞 [CQ:at,qq=30001] [CQ:at,qq=30002]",
        "[CQ:at,qq=10000] 赞 [CQ:at,qq=all] [CQ:at,qq=30001]",
    ):
        event, accepted, *_ = route(text)
        assert not accepted and "_fm_like_target" not in event, text
    event, accepted, *_ = route("赞 [CQ:at,qq=30001]", group_id=90002)
    assert not accepted and "_fm_like_target" not in event

    for qq in ("", "30002"):
        segments = [{"type": "at", "data": {"qq": qq}}]
        event, accepted, *_ = route("赞[CQ:at,qq=30001]", segments)
        assert accepted and event["_fm_like_target"] == (qq or "30001")
    event, accepted, *_ = route("赞[CQ:at,qq=30001]", [{"type": "at", "data": {"qq": "all"}}])
    assert not accepted and "_fm_like_target" not in event

    asyncio.run(exercise())
    logged = capsys.readouterr().out.splitlines()
    for sender, target, reason in (
        ("20001", "-", "missing_target"),
        ("20001", "-", "invalid_target"),
        ("20001", "30001,30002", "multiple_targets"),
        ("20003", "30001", "already_liked_today"),
        ("20001", "30003", "request_in_progress"),
        ("20001", "30004", "qq_like_max_returned_zero"),
    ):
        assert any(line.startswith(f"[fmbot-onebot] card_like group=90001 sender={sender} target={target} reason={reason}") for line in logged)


def test_owner_unaddressed_like_failure_replies_and_batch_fallback(tmp_path):
    import asyncio
    from fmbot.config import BotConfig, CredentialVault
    from fmbot.llm import LLMRouter
    from fmbot.onebot import OneBotClient
    from fmbot.react import ReactEngine
    from fmbot.skill_forge import SkillForge
    from fmbot.store import StateStore
    from fmbot.tools import ToolRegistry

    cfg = BotConfig(active_groups=["90001"], owner_ids=["2822751355"], bot_qq="10000")
    store = StateStore(tmp_path / "fmbot.db")
    tools = ToolRegistry(cfg, CredentialVault(), store, SkillForge(tmp_path / "sk", tmp_path / "ws"))
    calls = []
    remaining = {"n": 3}  # only 3 of today's quota left: batch of 10 must fall back to singles

    def fake_onebot(action, params):
        calls.append((action, dict(params)))
        if action == "get_friend_list":
            return {"status": "ok", "retcode": 0, "data": [{"user_id": 2822751355}]}
        if action == "send_like":
            if params["times"] > remaining["n"]:
                return {"status": "failed", "retcode": 100, "message": "点赞次数超过上限"}
            remaining["n"] -= params["times"]
            return {"status": "ok", "retcode": 0}
        return {"status": "ok", "retcode": 0}

    tools.ws_action = fake_onebot
    ob = OneBotClient(cfg, CredentialVault(), ReactEngine(cfg, CredentialVault(), store, LLMRouter(cfg, CredentialVault()), tools))
    replied = []

    async def fake_send_chunks(mtype, tid, chunks):
        replied.append((mtype, tid, chunks))

    ob._send_reply_chunks = fake_send_chunks  # type: ignore[method-assign]
    evt = {"post_type": "message", "message_type": "group", "group_id": 90001,
           "user_id": 2822751355, "sender": {"nickname": "Fixmood"},
           "raw_message": "赞我", "message": "赞我"}
    ok, txt, is_owner, _ = ob._should_handle(evt)
    assert ok is True and is_owner is True and evt["_fm_like_target"] == "2822751355"
    asyncio.run(ob._dispatch(evt, txt, is_owner, []))
    like_calls = [p for act, p in calls if act == "send_like"]
    assert like_calls[0]["times"] == 10  # batch tried first
    assert [p["times"] for p in like_calls[1:]] == [1, 1, 1, 1]  # singles fill 3, 4th hits quota
    assert any("3 个名片赞" in c for _, _, ch in replied for c in ch)

    # Quota exhausted: owner still gets an explicit reply, not silence.
    replied.clear()
    evt2 = dict(evt)
    ok2, txt2, is_owner2, _ = ob._should_handle(evt2)
    assert ok2 is True
    asyncio.run(ob._dispatch(evt2, txt2, is_owner2, []))
    assert any("点满" in c for _, _, ch in replied for c in ch)


def test_typing_domain_session_contract(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from io import BytesIO
    from urllib.error import HTTPError
    from fmbot import tools as tools_module

    cfg = BotConfig(domain_url="http://domain.test")
    registry = ToolRegistry(cfg, CredentialVault(), StateStore(tmp_path / "state.db"), SkillForge(tmp_path / "skills", tmp_path / "ws"))
    context = {"source": "matrix", "chat_id": "!room:test", "sender_id": "@user:test", "sender_name": "读者"}
    seen = []
    registry.mx_client = SimpleNamespace(send_literal_event_sync=lambda *_: "$out")

    def backend(url, body=None, **_):
        seen.append((url, body))
        if url.endswith("/continue"):
            raise HTTPError(url, 400, "Bad Request", None, BytesIO(b'{"message":"invalid length"}'))
        if url.endswith("/ai-contest/text"):
            return {"status": "published", "text": {"body": body["body"]}}
        return {"status": "segment", "message": "库文", "session_id": "s"}

    monkeypatch.setattr(tools_module, "_http_json", backend)
    start = {"action": "library_start", "length": 200, "difficulty": "普", "query": "风景"}
    result = registry.execute("typing_domain", start, context)
    assert result["ok"] and result["status"] == "segment" and result["message_id"] == "$out"
    result = registry.execute("typing_domain", {"action": "library_continue"}, context)
    assert result == {"ok": False, "http_status": 400, "error": "invalid length"}
    identity = {"platform": "matrix", "chat_id": "!room:test", "requester_id": "@user:test", "requester_name": "读者"}
    assert seen == [
        ("http://domain.test/library/session/start", {**identity, "query": "风景", "length": 200, "difficulty": "普"}),
        ("http://domain.test/library/session/sent", {"session_id": "s", "message_id": "$out"}),
        ("http://domain.test/library/session/continue", {**identity, "query": ""}),
    ]
    assert not registry.execute("typing_domain", start, {})["ok"]
    assert len(seen) == 3
    registry.execute("typing_domain", {"action": "ai_contest_publish", "text": "赛文正文", "title": "新赛文"}, context)
    assert seen[-1] == ("http://domain.test/ai-contest/text", {"body": "赛文正文", "title": "新赛文"})


def test_group_typing_quick_commands(tmp_path, monkeypatch):
    import asyncio
    from fmbot import onebot, tools as tools_module

    cfg = BotConfig(active_groups=["90001"], bot_qq="10000", group_gate_enabled=False)
    vault = CredentialVault()
    store = StateStore(tmp_path / "state.db")
    registry = ToolRegistry(cfg, vault, store, SkillForge(tmp_path / "skills", tmp_path / "ws"))
    client = onebot.OneBotClient(cfg, vault, ReactEngine(cfg, vault, store, None, registry))
    monkeypatch.setattr(onebot, "report_domain_event", lambda *args: None)
    requests = []
    replies = []

    def backend(url, body=None, **_):
        path = url.removeprefix(cfg.domain_url)
        requests.append((path, body))
        if path == "/ai-contest/text":
            return {"body": "赛文正文", "title": "题目", "competition_date": "2026-12-10", "difficulty": "普"}
        if path.startswith("/group-capability?"):
            return {"enabled": len(replies) < 4}
        if path == "/library/session/sent":
            return {"status": "ok"}
        return {"status": "segment", "session_id": "test-session", "message": "库文正文"}

    async def send_action(action, params):
        assert action == "send_group_msg" and params["group_id"] == 90001
        replies.append(params["message"])
        return {"status": "ok", "data": {"message_id": len(replies)}}

    monkeypatch.setattr(tools_module, "_http_json", backend)
    monkeypatch.setattr(client, "send_action", send_action)

    def event(text, group_id=90001):
        return {"post_type": "message", "message_type": "group", "user_id": 20001,
                "group_id": group_id, "raw_message": text, "sender": {"card": "群名片"}}

    async def exercise():
        for text in ("555", "文来200", "[CQ:at,qq=10000] 续段", "难1401", "发文"):
            if text == "发文":
                # Capability answers are cached for 60s; simulate expiry
                # so the externally disabled switch is observed.
                registry._capability_cache.clear()
            evt = event(text)
            accepted, cleaned, owner, images = client._should_handle(evt)
            assert accepted
            await client._dispatch(evt, cleaned, owner, images)

    assert not client._should_handle(event("555", group_id=90002))[0]
    assert not client._should_handle(event("今天打了 555"))[0]
    asyncio.run(exercise())
    assert replies == [
        "[FM/AI赛文·普] 《题目》 [字数4]\n赛文正文\n-----第555段 2026-12-10-FM赛文",
        "库文正文", "库文正文", "单次发文最多 1400 字。", "本群未开启文库发文。",
    ]
    identity = {"platform": "qq", "chat_id": "90001", "requester_id": "20001", "requester_name": "群名片", "query": ""}
    capability = "/group-capability?group_id=90001&capability=library"
    assert requests == [
        ("/group-capability?group_id=90001&capability=ai_contest", None),
        ("/ai-contest/text", None),
        (capability, None),
        ("/library/session/start", {**identity, "length": 200}),
        ("/library/session/sent", {"session_id": "test-session", "message_id": "2"}),
        # 续段 reuses the 60s capability cache: no second GET here.
        ("/library/session/continue-same", identity),
        ("/library/session/sent", {"session_id": "test-session", "message_id": "3"}),
        (capability, None),
    ]


@pytest.mark.parametrize(("text", "action", "query"), [
    ("fm jb", "rank_table_image", "100000"),
    ("fm jsb", "rank_table_image", "99999"),
    ("FM HB", "rank_table_image", "HB"),
    ("虎杯前三", "rank_table_image", "HB"),
    ("谁最快", "rank_table_image", "999"),
    ("全部排行榜", "all_ranks", None),
    ("成绩曲线", "contest_chart_image", "all"),
    ("FM 我的近2周虎杯成绩走势", "contest_chart_image", "HB"),
    ("FM停", "library_stop", None),
    ("文库", "library_stats", None),
])
def test_typing_shortcut_aliases(text, action, query):
    from fmbot.typing_quick import typing_quick_command

    command = typing_quick_command(text)
    assert command and command["action"] == action and command.get("query") == query


def test_typing_shortcut_parameters_and_false_matches():
    from fmbot.typing_quick import typing_quick_command

    assert typing_quick_command("FM 前500 100顺击5.5准98") == {
        "action": "library_single_start", "name": "前500", "length": 100,
        "order": "顺", "key_req": 5.5, "acc_req": 98,
    }
    assert typing_quick_command("中500")["order"] == "乱"
    assert "error" in typing_quick_command("前50099999")
    assert typing_quick_command("FM 我的近2周虎杯成绩走势")["days"] == 14
    for text in ("停", "jb", "今天打了555", "FM 为什么我的成绩曲线不对", "FM 明天的成绩曲线"):
        assert typing_quick_command(text) is None


def test_typing_score_quick_continues_and_sends_555_feedback(tmp_path, monkeypatch):
    import asyncio
    from fmbot import onebot, tools as tools_module

    cfg = BotConfig(active_groups=["90001"], bot_qq="10000")
    vault = CredentialVault()
    store = StateStore(tmp_path / "state.db")
    registry = ToolRegistry(cfg, vault, store, SkillForge(tmp_path / "skills", tmp_path / "ws"))
    client = onebot.OneBotClient(cfg, vault, ReactEngine(cfg, vault, store, None, registry))
    calls = []

    def backend(url, body=None, **_):
        path = url.removeprefix(cfg.domain_url)
        calls.append((path, body))
        if path == "/events/message":
            assert body["message_id"] == "42" and body["platform"] == "qq"
            return {"score_archived": True, "ai_contest_archived": True}
        if path == "/library/session/score":
            assert body["requester_id"] == "20001"
            return {"status": "segment", "message": "下一段", "session_id": "session"}
        if path == "/library/session/sent":
            assert body == {"session_id": "session", "message_id": "43"}
            return {"status": "ok"}
        assert path.startswith("/group-capability?")
        return {"enabled": True}

    def fetch(url, **_):
        assert "/contest/rank-table.png?contest=555" in url
        return b"rank", "image/png"

    media = []
    registry.ws_action = lambda action, params: media.append((action, params)) or {"status": "ok"}

    async def send_action(action, params):
        assert action == "send_group_msg" and params["message"] == "下一段"
        return {"status": "ok", "data": {"message_id": 43}}

    monkeypatch.setattr(onebot, "report_domain_event", lambda *args: pytest.fail("score archived twice"))
    monkeypatch.setattr(tools_module, "_http_json", backend)
    monkeypatch.setattr(tools_module, "fetch_bytes", fetch)
    monkeypatch.setattr(client, "send_action", send_action)
    event = {"post_type": "message", "message_type": "group", "message_id": 42, "group_id": 90001,
             "user_id": 20001, "raw_message": "第555段\n速度 120 字数 250"}
    accepted, text, owner, imgs = client._should_handle(event)
    assert accepted
    asyncio.run(client._dispatch(event, text, owner, imgs))
    paths = [path for path, _ in calls if not path.startswith("/group-capability")]
    # Archive and score now run concurrently; ack still follows the score.
    assert sorted(paths) == ["/events/message", "/library/session/score", "/library/session/sent"]
    assert paths.index("/library/session/sent") > paths.index("/library/session/score")
    assert len(media) == 1 and media[0][0] == "send_group_msg"


def test_matrix_typing_shortcuts_delivery_and_recall(tmp_path, monkeypatch):
    import asyncio
    from fmbot import matrix, tools as tools_module

    room = "!practice:test"
    cfg = BotConfig(matrix_enabled=True, matrix_active_rooms=[room], matrix_bot_id="@fm:test", matrix_qq_bridges={room: "90001"})
    vault = CredentialVault()
    store = StateStore(tmp_path / "state.db")
    registry = ToolRegistry(cfg, vault, store, SkillForge(tmp_path / "skills", tmp_path / "ws"))
    client = matrix.MatrixClient(cfg, vault, ReactEngine(cfg, vault, store, None, registry))
    registry.mx_client = client
    calls, sent, redactions, media = [], [], [], []

    def backend(url, body=None, **_):
        path = url.removeprefix(cfg.domain_url)
        calls.append((path, body))
        if path == "/library/stats":
            return {"texts": 30, "categories": {"fm_single_chars": 4}}
        if path.startswith("/group-capability?"):
            assert "group_id=90001" in path
            return {"enabled": True}
        if path == "/library/single/start":
            assert body["platform"] == "matrix" and body["chat_id"] == room
            assert body["requester_id"] == "@reader:test"
            assert (body["order"], body["key_req"], body["acc_req"]) == ("顺", 5.5, 98)
            return {"status": "segment", "message": "单字段", "session_id": "s"}
        if path == "/library/session/stop":
            return {"status": "stopped", "last_message_id": "$2"}
        if path == "/events/message":
            assert body["platform"] == "matrix" and body["message_id"] == "$in5"
            return {"ok": True, "score_archived": False}
        if path == "/library/session/score":
            return {"status": "segment", "message": "Matrix 续段", "session_id": "s"}
        if path.startswith("/competition/live?"):
            assert "source=champ" in path
            return {"status": "ok", "date": "2026-12-10"}
        return {"status": "ok"}

    def send_text(chat, message, *args):
        assert chat == room
        sent.append(message)
        return {"event_id": f"${len(sent)}"}

    def redact(method, path, body):
        redactions.append((method, path))
        return {"event_id": "$redacted"}

    def fetch(url, **_):
        if "/reports/score-chart.png?contest=all" in url:
            return b"curve", "image/png"
        assert "/reports/live-competition.png?source=champ&date=2026-12-10&combined=1" in url
        return b"leaderboard", "image/png"

    def send_media(chat, kind, body, **options):
        assert chat == room and kind == "image" and not options["mirror_to_qq"]
        media.append(body)
        return {"ok": True}

    monkeypatch.setattr(tools_module, "_http_json", backend)
    monkeypatch.setattr(tools_module, "fetch_bytes", fetch)
    monkeypatch.setattr(client, "send_text_sync", send_text)
    monkeypatch.setattr(client, "send_media_bytes_sync", send_media)
    monkeypatch.setattr(client, "_api_sync", redact)

    async def exercise():
        commands = ("文库", "前500100顺击5.5准98", "FM停", "成绩曲线", "fm jb", "第1段 速度 120 字数100")
        for index, text in enumerate(commands):
            event = {"type": "m.room.message", "event_id": f"$in{index}", "sender": "@reader:test",
                     "content": {"msgtype": "m.text", "body": text}}
            ok, cleaned, owner, eid = client._should_handle_event(room, event)
            assert ok
            await client._dispatch(room, event["sender"], cleaned, owner, eid,
                                   typing_command=event["_fm_typing_command"])

    asyncio.run(exercise())
    assert "30 份" in sent[0] and sent[1:] == ["单字段", "发文已停止，最近一段也已撤回。", "Matrix 续段"]
    assert ("/library/session/sent", {"session_id": "s", "message_id": "$2"}) in calls
    assert any(path == "/library/session/recalled" and body["message_ids"] == ["$2"] for path, body in calls)
    assert redactions[0][0] == "PUT" and "/redact/%242/" in redactions[0][1]
    assert media == [b"curve", b"leaderboard"]


def test_intent_tool_selection_and_blank_codex_model(tmp_path):
    from fmbot.llm import LLMRouter
    from fmbot.react import select_tool_schemas

    cfg, vault = BotConfig(codex_model="  ", primary_provider="agy"), CredentialVault(codex_api_key="test")
    router = LLMRouter(cfg, vault)
    assert router._provider_chain()[0][0] == "agy"
    assert next(row[3] for row in router._provider_chain() if row[0] == "codex") == BotConfig().codex_model
    store = StateStore(tmp_path / "state.db")
    tools = ToolRegistry(cfg, vault, store, SkillForge(tmp_path / "skills", tmp_path / "ws"))
    schemas = tools.openai_schemas(is_owner=False)
    assert select_tool_schemas("你好呀！", schemas) == []
    image_tools = {schema["function"]["name"] for schema in select_tool_schemas("你好", schemas, has_images=True)}
    assert "tool_enable" in image_tools and "ai_draw" not in image_tools
    selected = select_tool_schemas("帮我查虎杯赛文和抖音", schemas)
    names = {schema["function"]["name"] for schema in selected}
    assert {"typing_domain", "douyin_inspect"} <= names
    assert "ai_draw" not in names and "code_exec" not in names
    plain = {schema["function"]["name"] for schema in select_tool_schemas("秋天适合吃什么", schemas)}
    assert "tool_enable" in plain and "ai_draw" not in plain and len(plain) < len(schemas)
    weather = {schema["function"]["name"] for schema in select_tool_schemas("明天天气怎么样", schemas)}
    assert "web_search" in weather


def test_group_run_serialization_releases_cancelled_waiters(tmp_path):
    import asyncio

    store = StateStore(tmp_path / "state.db")

    async def exercise():
        entered = []
        async def wait(key):
            async with store.group_run(key):
                entered.append(key)
        async with store.group_run("first"):
            pending = asyncio.create_task(wait("first"))
            cancelled = asyncio.create_task(wait("first"))
            await wait("second")
            await asyncio.sleep(0)
            assert entered == ["second"]
            cancelled.cancel()
            with pytest.raises(asyncio.CancelledError):
                await cancelled
        await pending
        assert entered == ["second", "first"]
        assert not store._group_runs

    asyncio.run(exercise())


def test_all_typing_ranks_and_text_fallback():
    import asyncio
    from types import SimpleNamespace
    from fmbot.typing_quick import dispatch_typing_quick

    requests, replies = [], []

    def execute(tool, args, ctx):
        assert tool == "typing_domain"
        requests.append(args)
        if args["action"] == "contest_top":
            return {"message": "虎杯前三"}
        return {"ok": args.get("limit") == 50}

    async def send(text):
        replies.append(text)

    registry = SimpleNamespace(execute=execute)

    async def exercise():
        await dispatch_typing_quick(registry, {"action": "all_ranks"}, {"chat_id": "90"}, send)
        assert len(requests) == 11 and replies == []
        assert [args["query"] for args in requests[:5]] == ["HB", "100000", "99999", "100004", "555"]
        assert all(args["query"] == "999" and args["rank_group_id"] for args in requests[5:])
        await dispatch_typing_quick(registry, {"action": "rank_table_image", "query": "HB", "limit": 3},
                                    {"chat_id": "90"}, send)
        assert requests[-1] == {"action": "contest_top", "query": "HB", "limit": 3}
        assert replies == ["虎杯前三"]

    asyncio.run(exercise())


def test_bridged_qq_message_captured_in_mx_log_but_not_handled(tmp_path: Path):
    """MX room archive must stay in sync with linked QQ group: bridged
    @qq_ messages are logged, but handling stays with OneBot (no double reply)."""
    from fmbot.matrix import MatrixClient

    cfg = BotConfig(
        bot_qq="999888777",
        onebot_enabled=True,
        matrix_enabled=True,
        matrix_bot_id="@fm:example.org",
        matrix_active_rooms=["!moran:example.org"],
        matrix_qq_bridges={"!moran:example.org": "906230999"},
        active_groups=["906230999"],
    )
    vault = CredentialVault()
    store = StateStore(tmp_path / "mxsync.db")
    forge = SkillForge(tmp_path / "skills", tmp_path / "ws")
    tools = ToolRegistry(cfg, vault, store, forge)
    react = ReactEngine(cfg, vault, store, None, tools)  # type: ignore[arg-type]
    mx = MatrixClient(cfg, vault, react)
    evt = {
        "type": "m.room.message",
        "event_id": "$bridged1",
        "sender": "@qq_123456:pfeiwu.com",
        "content": {"msgtype": "m.text", "body": "fm 群里刚聊了什么"},
    }
    mx._capture_room_log("!moran:example.org", evt)
    rows = store.recent_room_logs("mx_room_!moran:example.org", limit=10)
    assert len(rows) == 1 and "群里刚聊了什么" in rows[0]["content"]
    assert mx._should_handle_event("!moran:example.org", dict(evt, event_id="$bridged2"))[0] is False
    # Global search must not double-count the bridged copy
    assert store.search_room_logs(keyword="群里刚聊了什么", conv_key="all")["total"] == 0
    assert store.search_room_logs(keyword="群里刚聊了什么", conv_key="mx_room_!moran:example.org")["total"] == 1
