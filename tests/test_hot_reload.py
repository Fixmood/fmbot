from __future__ import annotations

import asyncio
import gc
import json
import weakref
from contextlib import asynccontextmanager
from pathlib import Path

from fmbot import onebot, react, tools
from fmbot.config import BotConfig, CredentialVault
from fmbot.hot_reload import HandlerReloader
from fmbot.skill_forge import SkillForge
from fmbot.store import StateStore


def test_hot_reload_keeps_connections_and_inflight_handlers(tmp_path, capsys, monkeypatch):
    config, vault = BotConfig(onebot_enabled=True, proxy_enabled=False), CredentialVault()
    store = StateStore(tmp_path / "state.db")
    registry = tools.ToolRegistry(config, vault, store, SkillForge(tmp_path / "skills", tmp_path / "workspace"))
    engine = react.ReactEngine(config, vault, store, None, registry)
    client = onebot.OneBotClient(config, vault, engine)
    sources = tmp_path / "source"
    sources.mkdir()
    original = {}
    for module in (tools, react, onebot):
        source = Path(module.__file__)
        original[source.stem] = source.read_text()
        (sources / source.name).write_text(original[source.stem])

    reloader = HandlerReloader(sources, tools=registry, react=engine, onebot=client)
    live_tools, live_react, live_onebot = engine.tools, client.react, client._event_handlers
    pending = client._pending
    client._archived_by_url["https://img.test/a"] = "media:fm_archive_1"
    registry.ws_action = client.send_action_sync
    store.set_kv("conversation", "preserved")

    def write_generation(label):
        tool_source = original["tools"].replace(
            "    def _register_builtins(self) -> None:\n",
            "    def _register_builtins(self) -> None:\n"
            f"        self.register('reload_probe', 'reload probe', {{}}, lambda a, c: {{'label': {label!r}}})\n",
        )
        react_source = original["react"].replace(
            "        raw = (text or \"\").strip()\n",
            "        if text == 'reload_probe':\n"
            "            return self.tools.execute('reload_probe', {})['label']\n"
            "        raw = (text or \"\").strip()\n",
        )
        onebot_source = original["onebot"].replace(
            '        if evt.get("post_type") != "message" or not self.is_claimed_event(evt):\n',
            "        if evt.get('reload_probe'):\n"
            "            self._reload_probe_hook(evt['reload_probe'])\n"
            f"            return True, {label!r}, False, []\n"
            '        if evt.get("post_type") != "message" or not self.is_claimed_event(evt):\n',
        ).replace(
            '        mtype = str(evt.get("message_type") or "private")\n',
            "        if evt.get('reload_probe'):\n"
            "            self._reload_probe_reply(text, self.react.try_quick_command('reload_probe', '', True, '', ''))\n"
            "            return\n"
            '        mtype = str(evt.get("message_type") or "private")\n',
        )
        for name, text in (("tools", tool_source), ("react", react_source), ("onebot", onebot_source)):
            (sources / f"{name}.py").write_text(text)

    def apply():
        assert not reloader.poll()
        return reloader.poll()

    def probe():
        return live_react.try_quick_command("reload_probe", "test", True, "group", "1")

    write_generation("first")
    assert apply()
    first_tools = weakref.ref(reloader.current("tools"))
    assert probe() == "first"

    async def exercise():
        responses = asyncio.Queue()
        echoed = asyncio.get_running_loop().create_future()
        pending["echo"] = echoed

        def update(request):
            if request == "switch":
                socket = client._ws
                write_generation("second")
                assert apply()
                assert reloader._active["onebot"]._ws is socket

        async def incoming():
            yield json.dumps({"reload_probe": "switch"})
            assert await responses.get() == ("first", "first")
            yield json.dumps({"echo": "echo"})
            yield json.dumps({"reload_probe": "next"})
            assert await responses.get() == ("second", "second")
            client._running = False

        @asynccontextmanager
        async def connect(*args, **kwargs):
            yield incoming()

        client._reload_probe_hook = update
        client._reload_probe_reply = lambda *reply: responses.put_nowait(reply)
        monkeypatch.setattr(onebot.websockets, "connect", connect)
        await asyncio.wait_for(client.run_forever(), timeout=3)
        assert echoed.result() == {"echo": "echo"}
        assert live_onebot._ws is client._ws
        assert await asyncio.to_thread(probe) == "second"

    asyncio.run(exercise())
    gc.collect()
    assert first_tools() is None
    assert live_onebot._ws is client._ws
    assert live_onebot._pending is pending and "echo" in pending
    assert live_onebot._archived_by_url == {"https://img.test/a": "media:fm_archive_1"}
    assert live_tools.coder is registry.coder and live_tools.ws_action == registry.ws_action
    assert live_react.store.get_kv("conversation") == "preserved"
    assert sum(schema["function"]["name"] == "reload_probe" for schema in live_tools.openai_schemas()) == 1

    write_generation("broken")
    (sources / "react.py").write_text("def invalid(:\n")
    assert not apply()
    assert not reloader.poll()
    assert probe() == "second"
    assert capsys.readouterr().out.count("rejected") == 1

    write_generation("failed-registration")
    file = sources / "tools.py"
    file.write_text(file.read_text().replace("    def _register_builtins(self) -> None:\n",
                                           "    def _register_builtins(self) -> None:\n        raise RuntimeError('registry')\n"))
    assert not apply()
    assert probe() == "second"

    write_generation("incompatible")
    file = sources / "onebot.py"
    file.write_text(file.read_text().replace("        self._running = False", "        self._running = True"))
    assert not apply()
    assert probe() == "second"
    assert "restart required" in capsys.readouterr().out

    write_generation("recovered")
    assert apply()
    assert probe() == "recovered"
