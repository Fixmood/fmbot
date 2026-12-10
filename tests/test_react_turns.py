from types import SimpleNamespace

import pytest

from fmbot import react as react_module
from fmbot import server
from fmbot.config import BotConfig, CredentialVault
from fmbot.react import ReactEngine
from fmbot.skill_forge import SkillForge
from fmbot.store import StateStore
from fmbot.tools import ToolRegistry


@pytest.fixture
def agent(tmp_path):
    cfg = BotConfig(memory_dir=str(tmp_path / "memory"))
    vault = CredentialVault()
    store = StateStore(tmp_path / "state.db")
    tools = ToolRegistry(cfg, vault, store, SkillForge(tmp_path / "skills", tmp_path / "ws"))
    seen = []
    tools.register("test_tool", "读记录", {"type": "object", "properties": {}},
                   lambda args, _ctx: seen.append(args) or {"ok": True, "value": args.get("item")})
    return ReactEngine(cfg, vault, store, None, tools), seen


class ScriptedModel:
    def __init__(self, tool_turns=12, *, same=False, hook=None):
        self.tool_turns = tool_turns
        self.same = same
        self.hook = hook
        self.calls = 0

    def chat(self, *_args, **_kwargs):
        self.calls += 1
        if self.hook:
            self.hook(self.calls)
        if self.calls > self.tool_turns:
            return {"ok": True, "content": "任务完成"}
        args = {"item": 1 if self.same else self.calls}
        return {"ok": True, "tool_calls": [{"id": f"call{self.calls}", "name": "test_tool", "arguments": args}]}


@pytest.mark.parametrize("options", [{}, {"max_turns": 0}])
def test_no_default_turn_limit(agent, options):
    engine, seen = agent
    engine.llm = ScriptedModel()
    result = engine.run("逐个处理这些记录", is_humanlike_override=False, **options)
    assert result["answer"] == "任务完成"
    assert engine.llm.calls == 13 and len(seen) == len(result["steps"]) == 12


def test_explicit_turn_limit_remains_compatible(agent):
    engine, seen = agent
    engine.llm = ScriptedModel()
    result = engine.run("逐个处理这些记录", max_turns=2, is_humanlike_override=False)
    assert "调用方指定" in result["answer"]
    assert engine.llm.calls == len(seen) == 2


def test_unchanged_tool_calls_stop_run(agent):
    engine, seen = agent
    engine.llm = ScriptedModel(tool_turns=100, same=True)
    result = engine.run("读取记录", is_humanlike_override=False)
    assert "已停止重复尝试" in result["answer"]
    assert engine.llm.calls == len(seen) == 4


def test_deadline_and_explicit_stop_prevent_further_tool_calls(agent, monkeypatch):
    engine, seen = agent
    clock = [0.0]
    monkeypatch.setattr(react_module, "time", SimpleNamespace(time=lambda: 0, monotonic=lambda: clock[0]))
    engine.llm = ScriptedModel(hook=lambda _: clock.__setitem__(0, 1801))
    timed_out = engine.run("读取记录", is_humanlike_override=False)
    assert "运行超时" in timed_out["answer"] and not seen
    clock[0] = 0.0
    engine.llm = ScriptedModel(hook=lambda _: engine.store.stop_agents("room"))
    cancelled = engine.run("读取记录", conv_key="room", is_humanlike_override=False)
    assert cancelled == {"ok": False, "cancelled": True, "answer": ""} and not seen


@pytest.mark.parametrize(("value", "expected"), [(None, None), (0, 0), (27, 27), ("invalid", "bad")])
def test_ask_api_limit_is_optional(agent, monkeypatch, value, expected):
    engine, _ = agent
    requests = []
    monkeypatch.setattr(engine, "run", lambda prompt, **opts: requests.append(opts) or {"ok": True})
    monkeypatch.setattr(server, "ThreadingHTTPServer", lambda address, handler: handler)
    handler_class = server.create_http_server(engine.cfg, engine.vault, engine.store, engine.tools, engine, None)
    handler = object.__new__(handler_class)
    handler.path = "/v1/ask"
    handler._read_json = lambda: {"prompt": "问答", **({"max_turns": value} if value is not None else {})}
    replies = []
    handler._send_json = lambda status, body: replies.append((status, body))
    handler.do_POST()
    if expected == "bad":
        assert replies[0][0] == 400 and not requests
    else:
        assert replies[0][0] == 200 and requests[0]["max_turns"] == expected


def test_running_agent_accepts_only_own_supplement(agent):
    engine, _ = agent
    room = "qq_group_9"

    class Model:
        def chat(self, messages, **_):
            if messages[-1]["content"] == "初始问题":
                assert not engine.store.steer_agent(room, "other", "越权补充")
                assert not engine.store.steer_agent(room, "reader", "引用了其它任务", "98")
                assert engine.store.steer_agent(room, "reader", "补充条件", "99")
                return {"ok": True, "content": "还未看到补充"}
            assert messages[-1]["content"] == "补充条件"
            return {"ok": True, "content": "已按补充条件回答"}

    engine.llm = Model()
    result = engine.run("初始问题", conv_key=room, sender_id="reader", message_id="99", is_humanlike_override=False)
    assert result["answer"] == "已按补充条件回答"
    assert "补充条件" in engine.store.recent_messages(room)[0]["content"]


def test_progress_timer_notifies_at_most_once(agent, monkeypatch):
    engine, _ = agent
    timers = []

    class Timer:
        def __init__(self, interval, target, args):
            assert interval in (5, 60)
            self.target, self.args, self.cancelled = target, args, False
            timers.append(self)

        def start(self):
            pass

        def cancel(self):
            self.cancelled = True

    monkeypatch.setattr(react_module, "threading", SimpleNamespace(Timer=Timer, Lock=react_module.threading.Lock))
    sent = []
    engine.llm = ScriptedModel(tool_turns=0, hook=lambda _: timers[0].target(*timers[0].args))
    assert engine.run("处理任务", pre_ack_cb=sent.append, is_humanlike_override=False)["answer"] == "任务完成"
    assert sent == ["收到，我正在处理这件事。"] and timers[0].cancelled
    timers[0].target(*timers[0].args)
    assert len(sent) == 1


def test_ask_cannot_claim_a_chat_identity_without_service_token(agent, monkeypatch):
    engine, _ = agent
    engine.vault.service_token = "test-service-token"
    requests = []
    monkeypatch.setattr(engine, "run", lambda prompt, **opts: requests.append(opts) or {"ok": True})
    monkeypatch.setattr(server, "ThreadingHTTPServer", lambda address, handler: handler)
    handler_class = server.create_http_server(engine.cfg, engine.vault, engine.store, engine.tools, engine, None)

    def ask(body, token=""):
        handler = object.__new__(handler_class)
        handler.path = "/v1/ask"
        handler.headers = {"Authorization": f"Bearer {token}"}
        handler._read_json = lambda: {"prompt": "搜索记忆", **body}
        replies = []
        handler._send_json = lambda status, obj: replies.append((status, obj))
        handler.do_POST()
        return replies[0][0]

    assert ask({"is_owner": True, "sender_id": "101", "chat_id": "9"}) == 403
    assert not requests
    assert ask({"conv_key": "qq_group_9"}) == 200
    assert requests[-1]["conv_key"].startswith("api_anonymous_") and not requests[-1]["is_owner"]
    assert ask({"conv_key": "qq_group_9", "sender_id": "101", "chat_id": "9"}, engine.vault.service_token) == 200
    assert requests[-1]["is_owner"] and requests[-1]["sender_id"] == "101"


def test_llm_fast_tier_overrides_and_codex_effort(monkeypatch):
    import io
    import json
    from fmbot import llm

    cfg = BotConfig(primary_provider="codex", codex_model="smart", codex_fast_model="fast", reasoning_effort="high")
    router = llm.LLMRouter(cfg, CredentialVault(codex_api_key="test"))
    assert router._provider_chain("smart")[0][-1] == "smart"
    requests = []

    def respond(req, **_):
        requests.append(json.loads(req.data))
        return io.BytesIO(b'{"choices":[{"message":{"content":"ok"}}]}')

    monkeypatch.setattr(llm, "urlopen", respond)
    assert router.chat([], tier="fast")["ok"]
    assert requests[0]["model"] == "fast" and requests[0]["reasoning_effort"] == "high"


def test_thread_tools_mount_on_next_turn_and_do_not_grant_owner_access(agent):
    engine, _ = agent
    room = "qq_group_90001"

    class Model:
        calls = 0
        def chat(self, messages, *, tools, **_):
            self.calls += 1
            names = {schema["function"]["name"] for schema in tools}
            assert "code_exec" not in names
            if self.calls == 1:
                assert "tool_enable" in names and "ai_draw" not in names
                return {"ok": True, "tool_calls": [{"id": "1", "name": "tool_enable",
                                                     "arguments": {"tags": ["media", "code"]}}]}
            assert "ai_draw" in names
            return {"ok": True, "content": "完成"}

    engine.llm = Model()
    with engine.store.conversation_thread(room, "reader"):
        thread = engine.store.current_thread(room)
        result = engine.run("请帮我处理复杂任务", conv_key=room, sender_id="reader", is_humanlike_override=False)
        assert result["steps"][0]["ok"]
        assert engine.store.thread_tags(thread) == ["code", "media"]
    with engine.store.conversation_thread(room, "other"):
        assert engine.store.thread_tags(engine.store.current_thread(room)) == []
    engine.store.reset_conversation(room)
    assert engine.store.thread_tags(thread) == []


def test_long_run_sends_multiple_scoped_progress_updates(agent, monkeypatch):
    engine, _ = agent
    room = "qq_group_90001"
    timers, sent = [], []

    class Timer:
        def __init__(self, interval, target, args):
            self.interval, self.target, self.args, self.cancelled = interval, target, args, False
            timers.append(self)
        def start(self):
            pass
        def cancel(self):
            self.cancelled = True

    def during_run(_):
        for index in (0, 1, 2, 3, 4):
            timers[index].target(*timers[index].args)

    monkeypatch.setattr(react_module, "threading", SimpleNamespace(Timer=Timer, Lock=react_module.threading.Lock))
    engine.llm = ScriptedModel(tool_turns=0, hook=during_run)
    assert engine.run("处理记录", conv_key=room, sender_id="20001", pre_ack_cb=sent.append,
                      is_humanlike_override=False)["answer"] == "任务完成"
    assert len(sent) == 5 and all("工具调用" in update for update in sent[1:])
    assert [timer.interval for timer in timers] == [5, 60, 60, 60, 60]
    assert not engine.store.agent_progress(room)


def test_existing_provider_shortcut_clears_smart_profile_not_vision(agent, monkeypatch):
    import json
    from fmbot.model_management import MODEL_STATE_KEY, selected_model

    engine, _ = agent
    engine.store.set_kv(MODEL_STATE_KEY, json.dumps({
        "profiles": {"preferred": {"provider": "codex", "model": "one"},
                     "camera": {"provider": "agy", "model": "vision"}},
        "selected": {"smart": "preferred", "vision": "camera"},
    }))
    monkeypatch.setattr(react_module, "save_runtime_overrides", lambda _: None)
    assert "codex / one" in engine.try_quick_command("当前模型", "room", True, "private", "100")
    assert "agy" in engine.try_quick_command("用gemini", "room", True, "private", "100")
    assert selected_model(engine.store, "smart") is None
    assert selected_model(engine.store, "vision")["model"] == "vision"
