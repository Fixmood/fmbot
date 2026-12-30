from urllib.parse import parse_qs, urlsplit

import pytest

from fmbot import tools as tool_module
from fmbot.config import BotConfig, CredentialVault
from fmbot.skill_forge import SkillForge
from fmbot.store import StateStore
from fmbot.tools import ToolRegistry
from fmbot.typing_quick import typing_quick_command


@pytest.fixture
def typing(tmp_path, monkeypatch):
    cfg = BotConfig(domain_url="http://domain.test")
    store = StateStore(tmp_path / "state.db")
    calls, transport = [], []
    responses = {"/group-capability": {"enabled": True}, "/library/session/sent": {"stored": True}}
    transport_responses = {}

    def backend(url, payload=None, **options):
        parsed = urlsplit(url)
        query = {key: values[0] for key, values in parse_qs(parsed.query, keep_blank_values=True).items()}
        calls.append((parsed.path, query, payload))
        response = responses[parsed.path]
        return response(query, payload) if callable(response) else response

    def ws(action, params):
        transport.append((action, params))
        return transport_responses.get(action, {"status": "ok", "data": {"message_id": len(transport)}})

    monkeypatch.setattr(tool_module, "_http_json", backend)
    registry = ToolRegistry(cfg, CredentialVault(), store, SkillForge(tmp_path / "skills", tmp_path / "ws"), ws_action=ws)
    ctx = {"source": "qq", "chat_kind": "group", "chat_id": "9001", "sender_id": "101", "sender_name": "群友"}

    def execute(action, **args):
        eff_ctx = {**ctx, "typing_quick": True} if action in (
            "contest_chart_image", "rank_table_image", "ai_contest_leaderboard_image", "competition_score_image"
        ) else ctx
        return registry.execute("typing_domain", {"action": action, **args}, eff_ctx)

    return execute, registry, calls, transport, responses, transport_responses


def test_historical_contest_sends_literal_and_registers_session(typing):
    execute, registry, calls, transport, responses, _ = typing
    responses["/contest/session/start"] = {"status": "segment", "session_id": "historical",
                                           "message": "正文[CQ:at,qq=all]\n-----第9段"}
    result = execute("contest_send", query="江南", source="虎杯", date="2026-09-01")
    assert result["ok"] and result["message_id"] == "1"
    assert transport == [("send_group_msg", {"group_id": 9001, "message": [
        {"type": "text", "data": {"text": responses["/contest/session/start"]["message"]}},
    ]})]
    assert calls[-2:] == [
        ("/contest/session/start", {}, {"platform": "qq", "chat_id": "9001", "requester_id": "101",
                                        "requester_name": "群友", "query": "江南", "allow_english": False, "source": "虎杯", "date": "2026-09-01"}),
        ("/library/session/sent", {}, {"session_id": "historical", "message_id": "1"}),
    ]
    assert registry.store.is_bot_reply("qq_group_9001", "1")


def test_continue_previous_retracts_before_send_and_records_only_successes(typing):
    execute, _, calls, transport, responses, ws = typing
    responses["/library/session/continue-previous"] = {
        "status": "segment", "session_id": "s", "recall_message_id": "81", "message": "上一篇下一段",
    }
    responses["/library/session/recalled"] = {"status": "ok", "marked": 1}
    result = execute("library_continue_previous")
    assert result["ok"] and result["recalled"] == ["81"]
    assert [action for action, _ in transport] == ["delete_msg", "send_group_msg"]
    assert [path for path, _, _ in calls][-2:] == ["/library/session/recalled", "/library/session/sent"]
    assert calls[-2][2]["message_ids"] == ["81"]

    transport.clear()
    calls.clear()
    ws["delete_msg"] = {"status": "failed"}
    result = execute("library_continue_previous")
    assert not result["ok"] and result["recall_failures"] == ["81"]
    assert not any(path == "/library/session/recalled" for path, _, _ in calls)
    assert calls[-1][0] == "/library/session/sent"

    responses["/library/session/recall-recent"] = {"status": "ok", "message_ids": ["81", "82"]}
    assert not execute("library_recall_recent", count=2)["ok"]
    assert calls[-1][2]["count"] == 2

    ws.pop("delete_msg")
    responses["/library/session/stop"] = {"status": "stopped", "last_message_id": "82", "message": "发文已停止。"}
    assert execute("library_stop")["recalled"] == ["82"]
    assert calls[-1][2]["message_ids"] == ["82"]


def test_failed_send_skips_ack_and_failed_ack_preserves_sent_id(typing):
    execute, registry, calls, _, responses, ws = typing
    responses["/library/session/start"] = {"status": "segment", "session_id": "s", "message": "正文"}
    ws["send_group_msg"] = {"status": "failed"}
    assert not execute("library_start", query="园林", genre="历史")["ok"]
    assert calls[-1][0] == "/library/session/start"
    assert calls[-1][2]["genre"] == "历史"
    ws["send_group_msg"] = {"status": "ok", "data": {"message_id": 99}}
    responses["/library/session/sent"] = {"stored": False}
    result = execute("library_start")
    assert not result["ok"] and result["message_id"] == "99"
    assert registry.store.is_bot_reply("qq_group_9001", "99")


def test_ai_publish_reuses_original_date_and_obeys_capability(typing):
    execute, registry, calls, transport, responses, _ = typing
    responses["/ai-contest/text"] = {
        "status": "existing", "text": {"body": "已保存正文", "title": "旧题", "date": "2026-09-01"},
    }
    assert execute("ai_contest_publish", text="新正文", date="2026-09-01")["ok"]
    assert calls[0][1]["capability"] == "ai_contest"
    assert calls[1][2] == {"body": "新正文", "date": "2026-09-01"}
    assert "已保存正文\n-----第555段 2026-09-01" in transport[0][1]["message"][0]["data"]["text"]
    responses["/group-capability"] = {"enabled": False}
    registry._capability_cache.clear()  # simulate 60s cache expiry
    assert execute("ai_contest_publish")["disabled"]
    assert calls[-1][0] == "/group-capability" and len(transport) == 1


def test_reports_pass_filters_and_reject_wrong_date(typing, monkeypatch):
    execute, _, calls, transport, responses, _ = typing
    responses["/contest/search"] = [{"title": "江南"}]
    responses["/competition/summary"] = {"best_speed": 155, "average_speed": 120}
    responses["/analysis/scores"] = {"status": "ok"}
    responses["/competition/live"] = {"status": "ok", "date": "2026-01-05"}
    fetched = []

    def fetch(url, **_):
        parsed = urlsplit(url)
        fetched.append((parsed.path, parse_qs(parsed.query)))
        return b"png", "image/png"

    monkeypatch.setattr(tool_module, "fetch_bytes", fetch)
    assert execute("contest_search", source="虎杯", date="2026-01-05", query="江南")["items"]
    assert calls[-1][1] == {"q": "江南", "source": "虎杯", "date": "2026-01-05", "limit": "10"}
    assert execute("competition_summary", name="南山", source="虎杯")["best_speed"] == 155
    assert calls[-1][1] == {"user_id": "", "name": "南山", "source": "虎杯"}
    execute("competition_summary", user_id="201", source="五笔修炼基地", start_date="2026-01-01", end_date="2026-01-05")
    assert calls[-1][:2] == ("/analysis/scores", {"user_id": "201", "name": "", "source": "五笔修炼基地",
                                              "start_date": "2026-01-01", "end_date": "2026-01-05", "days": "1", "scope": "contest"})
    assert execute("contest_chart_image", query="999", mode="trend", group="梦幻打字阁",
                   name="南山", metric="accuracy", days=14)["ok"]
    chart = fetched[-1][1]
    assert chart["group_id"] == ["梦幻打字阁"] and chart["metric"] == ["accuracy"]
    assert chart["name"] == ["南山"] and chart["user"] == ["南山"] and chart["days"] == ["14"]
    assert execute("contest_chart_image", query="555", mode="trend", days=30)["ok"]
    assert fetched[-1][1]["user"] == ["101"] and fetched[-1][1]["days"] == ["30"]
    assert execute("contest_chart_image", query="555", mode="trend")["ok"]
    assert fetched[-1][1]["days"] == ["0"]  # 省略天数=全部历史
    assert execute("contest_chart_image", query="HB", mode="trend", days=7)["ok"]
    assert fetched[-1][1]["days"] == ["7"]
    def ambiguous_fetch(url, **_):
        from urllib.error import HTTPError
        import io as _io
        raise HTTPError(url, 409, "conflict", {}, _io.BytesIO(
            b'{"error":"ambiguous_user","message":"matched multiple"}'))
    monkeypatch.setattr(tool_module, "fetch_bytes", ambiguous_fetch)
    ambiguous = execute("contest_chart_image", query="555", mode="trend", user="leaf")
    assert ambiguous["ambiguous"] and ambiguous["message"] == "matched multiple"
    monkeypatch.setattr(tool_module, "fetch_bytes", fetch)
    assert execute("rank_table_image", query="HB", date="2026-01-05")["ok"]
    assert fetched[-1] == ("/reports/live-competition.png", {"source": ["tiger"], "date": ["2026-01-05"], "combined": ["1"]})
    assert not execute("rank_table_image", query="HB", date="2026-01-06")["ok"]
    assert not execute("contest_search", date="2026-02-30")["ok"]
    assert len(fetched) == len(transport) == 5


def test_library_search_and_pick_filter_classified_genre_and_form(typing):
    execute, _, calls, _, responses, _ = typing
    rows = [
        {"text_id": "1", "primary_genre": "历史", "form": "小说"},
        {"text_id": "2", "primary_genre": "历史", "form": "散文"},
        {"text_id": "3", "primary_genre": "生活", "form": "散文"},
    ]
    responses["/library/list"] = lambda query, _: {
        "ok": True, "items": rows[int(query["offset"]):int(query["offset"]) + 1], "has_more": int(query["offset"]) < 2,
    }
    responses["/library/text"] = {"ok": True, "item": {"text_id": "2", "content": "正文"}}
    assert execute("library_search", query="风景", genre="历史", form="散文", difficulty="普", limit=1)["items"] == [rows[1]]
    assert [q["offset"] for _, q, _ in calls] == ["0", "1"]
    assert calls[-1][1]["difficulty"] == "普"
    assert execute("library_pick", genre="历史", form="散文")["item"]["text_id"] == "2"
    assert calls[-1][1]["id"] == "2"


def test_quick_rank_keeps_date_group_and_metric():
    assert typing_quick_command("FM 2026年1月5日虎杯排行榜") is None
    assert typing_quick_command("梦幻打字阁排行榜")["group"] == "776227233"
    chart = typing_quick_command("FM 「南山」的近2周虎杯键准曲线")
    assert chart["user"] == "南山" and chart["days"] == 14 and chart["metric"] == "accuracy"


def test_novel_tool_uses_reader_scope_and_recalls_last_delivery(typing):
    _, registry, calls, transport, responses, ws = typing
    ctx = {"source": "qq", "chat_kind": "private", "chat_id": "101", "sender_id": "101", "sender_name": "书友"}

    def read(action, **args):
        return registry.execute("fanqie_reading", {"action": action, **args}, ctx)

    responses.update({
        "/novel/books": lambda q, _: (
            {"ok": True, "items": [{"title": "斩神", "author": "作者"}]} if q else
            {"status": "ok", "message": "书单：斩神", "book_lines": ["斩神"]}
        ),
        "/novel/start": {"status": "segment", "message": "第一段", "segment_id": 9},
        "/novel/continue": {"status": "segment", "message": "章首", "restarted": True},
        "/novel/next": {"status": "segment", "message": "下一章"},
        "/novel/jump": {"status": "segment", "message": "第三章"},
        "/novel/progress": {"status": "progress", "message": "第 3 章"},
        "/novel/stats": {"status": "stats", "count": 5, "message": "练了 5 段"},
        "/novel/stop": {"status": "stopped", "message": "已停止《斩神》。"},
    })
    assert not read("jump")["ok"] and not read("start", book="斩神", length=1401)["ok"]
    assert read("search", book="斩神")["items"][0]["title"] == "斩神"
    assert read("books")["book_lines"] == ["斩神"]
    assert read("start", book="斩神", chapter=2, length=120)["message_id"] == "1"
    assert calls[-1][2] == {"platform": "qq", "chat_id": "101", "requester_id": "101", "requester_name": "书友",
                           "book": "斩神", "chapter": 2, "length": 120}
    assert read("continue", restart=True)["recalled"] == ["1"]
    assert calls[-1][2]["restart"] is True
    assert read("next")["message_id"] == "4"
    ws["send_private_msg"] = {"status": "failed"}
    assert not read("jump", chapter=3)["ok"]
    ws.pop("send_private_msg")
    assert read("progress")["message"] == "第 3 章"
    assert read("stats", book="斩神")["count"] == 5
    assert read("stop")["recalled"] == ["4"]
    assert registry.store.is_bot_reply("qq_priv_101", "4")
    assert [params for action, params in transport if action == "delete_msg"] == [{"message_id": 1}, {"message_id": 4}]
    assert not any(path == "/library/session/recalled" for path, _, _ in calls)

    other = {**ctx, "chat_kind": "group"}
    result = registry.execute("fanqie_reading", {"action": "stop"}, other)
    assert result["recalled"] == []


@pytest.mark.parametrize(("text", "action", "fields"), [
    ("番茄找书 斩神", "novel_search", {"book": "斩神"}),
    ("FM 打番茄小说《The Novel》从第3章每段150字", "novel_start", {"book": "The Novel", "chapter": 3, "length": 150}),
    ("小说续读", "novel_continue", {}),
    ("FM 继续", "novel_continue", {}),
    ("FM 跳到第100章", "novel_jump", {"chapter": 100}),
    ("番茄下一章", "novel_next", {}),
    ("FM 我打到哪了", "novel_progress", {}),
    ("番茄书单", "novel_books", {}),
    ("小说《斩神》统计", "novel_stats", {"book": "斩神"}),
    ("番茄停止", "novel_stop", {}),
])
def test_novel_shortcuts(text, action, fields):
    assert typing_quick_command(text) == {"action": action, **fields}
    assert typing_quick_command("我们继续聊小说剧情") is None


def test_onebot_private_shortcuts_forwards_rankings_and_routes_novel(typing, monkeypatch):
    import asyncio

    from fmbot import onebot
    from fmbot.react import ReactEngine

    _, registry, calls, _, responses, _ = typing
    cfg = registry.cfg
    cfg.active_users = ["101"]
    cfg.active_groups = ["9001"]
    cfg.bot_qq = "10000"
    client = onebot.OneBotClient(cfg, registry.vault, ReactEngine(cfg, registry.vault, registry.store, None, registry))
    monkeypatch.setattr(onebot, "report_domain_event", lambda *_: None)
    responses.update({
        "/library/session/start": {"status": "segment", "session_id": "lib", "message": "库文"},
        "/library/session/score": {"status": "ignored"},
        "/events/message": {"ok": True},
        "/novel/start": {"status": "segment", "message": "小说首段"},
        "/novel/score": {"status": "segment", "message": "小说自动续段"},
        "/library/session/stop": {"status": "idle"},
        "/novel/stop": {"status": "stopped", "message": "已停止小说"},
        "/ai-contest/text": {"body": "今日赛文"},
    })
    sent = []
    fail_forward = False

    async def transport(action, params, **_):
        sent.append((action, params))
        if fail_forward and action.endswith("forward_msg"):
            return {"status": "failed"}
        return {"status": "ok", "data": {"message_id": len(sent)}}

    monkeypatch.setattr(client, "send_action", transport)

    def event(text, uid=101, group=None):
        evt = {"post_type": "message", "message_type": "group" if group else "private",
               "user_id": uid, "raw_message": text, "message_id": 80}
        if group:
            evt["group_id"] = group
        return evt

    async def handle(evt):
        accepted, cleaned, owner, images = client._should_handle(evt)
        assert accepted and evt.get("_fm_typing_command")
        await client._dispatch(evt, cleaned, owner, images)

    async def exercise():
        nonlocal fail_forward
        await handle(event("555"))
        await handle(event("文来120"))
        await handle(event("全部排行榜"))
        await handle(event("全部排行榜", group=9001))
        await handle(event("打番茄小说《斩神》"))
        await handle(event("第9段 速度 120 字数100"))
        await handle(event("FM停"))
        fail_forward = True
        await handle(event("全部排行榜"))

    assert not client._should_handle(event("555", uid=102))[0]
    ordinary = event("普通私聊")
    assert client._should_handle(ordinary)[0] and "_fm_typing_command" not in ordinary
    asyncio.run(exercise())
    assert [name for name, _ in sent] == [
        "send_private_msg", "send_private_msg", "send_private_forward_msg", "send_group_forward_msg",
        "send_private_msg", "send_private_msg", "delete_msg", "send_private_msg",
        "send_private_forward_msg", "send_private_msg",
    ]
    assert sent[1][1]["user_id"] == 101
    nodes = sent[2][1]["messages"]
    def boards(entries):
        return [(node["data"]["content"][0]["data"]["text"],
                 node["data"]["content"][1]["data"]["file"].split("&_=")[0])
                for node in entries]

    assert len(nodes) == 11 and boards(nodes) == boards(sent[3][1]["messages"])
    assert nodes[0]["data"]["content"][0]["data"]["text"].strip() == "虎杯排行榜"
    assert nodes[0]["data"]["content"][1]["data"]["file"].startswith("http://domain.test/contest/rank-table.png?")
    assert "梦幻打字阁" in nodes[5]["data"]["content"][0]["data"]["text"]
    assert registry.store.is_bot_reply("qq_priv_101", "3") and registry.store.is_bot_reply("qq_group_9001", "4")
    assert sent[6][1] == {"message_id": 6}
    assert "失败" in sent[-1][1]["message"]
    assert [path for path, _, _ in calls].count("/library/session/sent") == 1
    assert next(payload for path, _, payload in calls if path == "/events/message")["group_id"] == ""


def test_matrix_novel_shortcuts_send_literal_and_recall_in_original_room(typing, monkeypatch):
    import asyncio

    from fmbot.matrix import MatrixClient
    from fmbot.react import ReactEngine

    _, registry, calls, _, responses, _ = typing
    cfg = registry.cfg
    room = "!reading:test"
    cfg.matrix_enabled = True
    cfg.matrix_active_rooms = [room]
    cfg.matrix_direct_rooms = [room]
    cfg.matrix_bot_id = "@fm:test"
    client = MatrixClient(cfg, registry.vault, ReactEngine(cfg, registry.vault, registry.store, None, registry))
    responses["/novel/start"] = {"status": "segment", "message": "[image] https://example.test/literal"}
    responses["/novel/stop"] = {"status": "stopped", "message": "已停止小说"}
    sent, redactions = [], []

    def send(chat, body, txn):
        sent.append((chat, body))
        return f"$out{len(sent)}"

    def redact(chat, event_id):
        redactions.append((chat, event_id))
        return True

    monkeypatch.setattr(client, "send_literal_event_sync", send)
    monkeypatch.setattr(client, "redact_sync", redact)

    async def exercise():
        for index, text in enumerate(("打番茄小说《斩神》", "番茄停止")):
            evt = {"type": "m.room.message", "event_id": f"$in{index}", "sender": "@reader:test",
                   "content": {"msgtype": "m.text", "body": text}}
            ok, cleaned, owner, eid = client._should_handle_event(room, evt)
            assert ok and evt.get("_fm_typing_command")
            await client._dispatch(room, evt["sender"], cleaned, owner, eid, typing_command=evt["_fm_typing_command"])

    asyncio.run(exercise())
    assert sent == [(room, "[image] https://example.test/literal"), (room, "已停止小说，最近一段也已撤回。")]
    assert redactions == [(room, "$out1")]
    assert calls[0][2]["platform"] == "matrix" and calls[0][2]["requester_id"] == "@reader:test"


def test_legacy_contest_text_uses_existing_domain_pick_endpoint(typing):
    execute, _, calls, _, responses, _ = typing
    responses["/contest/pick"] = {"title": "旧赛文", "content": "正文"}
    assert execute("contest_text", source="虎杯", date="2026-01-05")["title"] == "旧赛文"
    assert calls[-1] == ("/contest/pick", {"q": "", "source": "虎杯", "date": "2026-01-05"}, None)
