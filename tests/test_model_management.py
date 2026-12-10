import io
import json
from urllib.error import HTTPError

from fmbot import llm, server, tools
from fmbot.config import BotConfig, CredentialVault
from fmbot.llm import LLMRouter
from fmbot.model_management import MODEL_STATE_KEY, account_balance, manage_models
from fmbot.skill_forge import SkillForge
from fmbot.store import StateStore


def setup(tmp_path):
    cfg = BotConfig(agy_url="http://agy.test", codex_url="http://codex.test",
                    deepseek_url="https://deepseek.test", primary_provider="codex")
    vault = CredentialVault(codex_api_key="codex-private", deepseek_api_key="deepseek-private",
                            service_token="service-secret")
    store = StateStore(tmp_path / "state.db")
    return cfg, vault, store


def test_model_crud_vision_slot_and_validation_does_not_fallback(tmp_path, monkeypatch):
    cfg, vault, store = setup(tmp_path)
    calls = []

    def respond(request, **kwargs):
        payload = json.loads(request.data)
        calls.append((request.full_url, payload, dict(request.header_items())))
        if payload["model"] == "bad":
            raise HTTPError(request.full_url, 400, "bad model", {}, io.BytesIO(b"unknown model"))
        content = "RED" if isinstance(payload["messages"][-1]["content"], list) else "OK"
        return io.BytesIO(json.dumps({"choices": [{"message": {"content": content}}]}).encode())

    monkeypatch.setattr(llm, "urlopen", respond)

    def manage(action, **args):
        return manage_models(cfg, vault, store, {"action": action, **args})

    assert manage("add", name="fast", provider="deepseek", model="ds-fast")["ok"]
    assert manage("add", name="photos", provider="agy", model="vision-1", vision=True)["ok"]
    assert calls[-1][1]["messages"][0]["content"][1]["image_url"]["url"].startswith("data:image/png;base64,")
    assert not manage("select", name="fast", slot="vision")["ok"]
    assert manage("select", name="photos", slot="vision")["selected"] == {"vision": "photos"}
    assert manage("select", name="fast", slot="fast")["ok"]
    calls.clear()
    assert not manage("edit", name="fast", model="bad")["ok"]
    assert len(calls) == 1 and calls[0][0].startswith(cfg.deepseek_url)
    assert manage("status")["profiles"]["fast"]["model"] == "ds-fast"
    assert not manage("delete", name="fast")["ok"]
    reopened = StateStore(store.db_path)
    router = LLMRouter(cfg, vault, reopened)
    assert router.chat([{"role": "user", "content": "probe"}], tier="fast")["provider"] == "deepseek:ds-fast"
    assert router.chat([{"role": "user", "content": "probe"}], tier="vision")["provider"] == "agy:vision-1"
    assert calls[-1][2]["X-fm-raw"] == "1"
    assert manage("edit", name="fast", model="new")["ok"]
    assert manage("reset", slot="fast")["selected"] == {"vision": "photos"}
    assert manage("delete", name="fast")["ok"]


def test_model_catalog_preserves_concurrent_writer(tmp_path, monkeypatch):
    cfg, vault, store = setup(tmp_path)

    def probe(_self, *_args, **_kwargs):
        store.set_kv(MODEL_STATE_KEY, '{"profiles": {"newer": {}}, "selected": {}}')
        return {"ok": True, "content": "OK"}

    monkeypatch.setattr(LLMRouter, "chat", probe)
    assert not manage_models(cfg, vault, store, {"action": "add", "name": "old", "provider": "agy", "model": "one"})["ok"]
    assert "newer" in store.get_kv(MODEL_STATE_KEY) and "old" not in store.get_kv(MODEL_STATE_KEY)


def test_quota_filters_secrets_and_legacy_codex_windows(tmp_path):
    cfg, vault, _ = setup(tmp_path)
    vault.tavily_keys = ["tv-secret"]
    calls = []

    def fetch(url, **kwargs):
        calls.append((url, kwargs))
        if "/codex/quota" in url:
            return {"available": True, "fields": [["5 小时", "剩余 84%，12-10 16:25 重置（北京时间）"], ["credential", "keep-private"]]}
        if "tavily" in url:
            return {"account": {"plan_limit": 1000, "plan_usage": 950, "email": "private-email"}}
        return {"is_available": True, "balance_infos": [{"currency": "CNY", "total_balance": "2.5", "token": "secret"}]}

    result = account_balance(cfg, vault, "all", fetch)
    assert result["providers"]["codex"]["usage"]["windows"] == [{"window": "5 小时", "remaining_percent": 84.0, "reset_beijing": "12-10 16:25"}]
    assert result["providers"]["tavily"]["usage"]["account"] == {"plan_limit": 1000, "plan_usage": 950}
    assert result["providers"]["deepseek"]["usage"]["balance_infos"] == [{"currency": "CNY", "total_balance": "2.5"}]
    assert "private" not in json.dumps(result)
    assert not result["providers"]["weilai"]["ok"] and len(calls) == 3


def test_model_http_and_bridge_control_require_owner_or_service_token(tmp_path, monkeypatch):
    cfg, vault, store = setup(tmp_path)
    registry = tools.ToolRegistry(cfg, vault, store, SkillForge(tmp_path / "skills", tmp_path / "ws"))
    calls = []

    def backend(url, payload=None, **kwargs):
        calls.append((url, payload, kwargs))
        return {"ok": True, "model": "gpt-model", "effort": "high", "available_models": [{"model": "gpt-model"}]}

    monkeypatch.setattr(tools, "_http_json", backend)
    assert not registry.execute("chat_model_manage", {"action": "codex_bridge_status"})["ok"]
    assert registry.execute("chat_model_manage", {"action": "codex_bridge_set", "model": "gpt-model", "effort": "high"},
                            {"is_owner": True})["scope"] == "codex_bridge"
    assert calls[0][0] == "http://codex.test/v1/model-config"
    assert calls[0][1] == {"model": "gpt-model", "effort": "high"}
    monkeypatch.setattr(server, "ThreadingHTTPServer", lambda address, handler: handler)
    handler_type = server.create_http_server(cfg, vault, store, registry, None, None)

    def request(token):
        handler = object.__new__(handler_type)
        handler.headers = {"Authorization": f"Bearer {token}"}
        handler.path = "/v1/models"
        out = []
        handler._send_json = lambda status, result: out.append((status, result))
        handler.do_GET()
        return out[0]

    assert request("invalid")[0] == 403
    assert request(vault.service_token)[0] == 200


def test_raw_bridge_rejects_inline_tool_calls_outside_selected_schemas(tmp_path, monkeypatch):
    cfg, vault, store = setup(tmp_path)
    cfg.primary_provider = "agy"

    def respond(request, **_):
        assert request.get_header("X-fm-raw") == "1"
        content = '[[TOOL_CALL:{"name":"code_exec","arguments":{}}]]'
        return io.BytesIO(json.dumps({"choices": [{"message": {"content": content}}]}).encode())

    monkeypatch.setattr(llm, "urlopen", respond)
    router = LLMRouter(cfg, vault, store)
    for schema in ([], [{"function": {"name": "web_search"}}]):
        result = router.chat([], tools=schema)
        assert result["ok"] and not result["tool_calls"] and not result["content"]
