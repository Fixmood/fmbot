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
