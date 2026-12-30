"""自然语言查榜/曲线：模型意图必须过服务端校验才出图。"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fmbot.typing_quick import (dispatch_typing_quick, typing_quick_command,
                               validate_typing_query_intent as validate)


def test_rank_natural():
    assert validate({"kind": "rank", "contest": "tiger"}, "虎杯现在谁最快")["query"] == "HB"
    assert validate({"kind": "rank", "contest": "championship"}, "锦标赛榜发我看看")["query"] == "100000"
    assert validate({"kind": "rank", "contest": "speed"}, "极速杯前三都有谁")["limit"] == 3
    assert validate({"kind": "rank", "contest": "ai555"}, "555的排名给我")["query"] == "555"


def test_double_all_group():
    assert validate({"kind": "double_rank"}, "虎杯和锦标赛的榜都发一下")["action"] == "double_ranks"
    assert validate({"kind": "all_ranks"}, "全部排行榜都来一份")["action"] == "all_ranks"
    assert validate({"kind": "group_rank", "group_name": "current"}, "我们群的赛文榜呢")["query"] == "999"
    named = validate({"kind": "group_rank", "group_name": "梦幻打字阁"}, "梦幻打字阁的排行榜")
    assert named["rank_group_id"] == "776227233"


def test_chart_people_and_days():
    mine = validate({"kind": "chart", "contest": "ai555", "person_type": "self"},
                    "我555最近打得怎么样")
    assert mine["self"] is True and mine["days"] == 0
    other = validate({"kind": "chart", "contest": "ai555", "person_type": "name",
                      "person_name": "leaf", "days": 7}, "看看leaf近7天的555成绩曲线")
    assert other["user"] == "leaf" and other["days"] == 7
    mention = validate({"kind": "chart", "contest": "tiger", "person_type": "mention"},
                       "查一下他的虎杯曲线", ["123456"])
    assert mention["user"] == "123456"
    week = validate({"kind": "chart", "contest": "tiger", "person_type": "self", "days": 7},
                    "我的虎杯曲线，近一周的")
    assert week["days"] == 7


def test_mismatch_asks_instead_of_guessing():
    # 模型把别人说成自己、编名字、赛事对不上、天数无依据：全部先问。
    for intent, text in [
        ({"kind": "chart", "contest": "tiger", "person_type": "self"}, "leaf的虎杯成绩曲线"),
        ({"kind": "chart", "contest": "tiger", "person_type": "name", "person_name": "bob"},
         "leaf的虎杯成绩曲线"),
        ({"kind": "rank", "contest": "speed"}, "虎杯排行榜"),
        ({"kind": "chart", "contest": "ai555", "person_type": "self", "days": 30},
         "我的555成绩曲线"),
        ({"kind": "chart", "contest": "tiger", "person_type": "mention"}, "查一下他的虎杯曲线"),
        ({"kind": "double_rank"}, "把榜发一下"),
    ]:
        result = validate(intent, text)
        assert result["needs_clarification"] is True, (intent, text, result)


def test_contest_text_request_variants():
    # 2026-12-21 梦幻打字阁原话：必须规则直达当前群今日群赛文（段号 999）。
    for text in ("FM 帮我叫一下群赛文", "fm 帮我叫一下群999赛文",
                 "fm 帮我叫一下今天的群999赛文", "fm 发一下今天的赛文",
                 "fm 群赛文", "fm 999赛文"):
        command = typing_quick_command(text)
        assert command["action"] == "contest_text_send", (text, command)
        assert command["contest"] == "999", (text, command)
    named = typing_quick_command("fm 梦幻打字阁赛文")
    assert named["contest"] == "999" and named["group"] == "776227233"
    # 其他赛事各自段号；555 发文，fm 555 仍查榜。
    assert typing_quick_command("fm 发虎杯赛文")["contest"] == "HB"
    assert typing_quick_command("fm 叫一下锦标赛赛文")["contest"] == "100000"
    assert typing_quick_command("fm 发极速杯赛文")["contest"] == "99999"
    assert typing_quick_command("fm 发极速联赛赛文")["contest"] == "100004"
    assert typing_quick_command("fm 发555赛文") == {"action": "ai_contest_text"}
    assert typing_quick_command("fm 555")["action"] == "rank_table_image"
    assert typing_quick_command("555") == {"action": "ai_contest_text"}
    # 喊别人/教指令不截胡；没喊 FM 不触发；裸赛事名不发文。
    assert typing_quick_command("fm 让小二叫一下今天的群999赛文") is None
    assert typing_quick_command("fm 这个是叫当天群999赛文的指令，你学一下") is None
    assert typing_quick_command("帮我叫一下群赛文") is None
    assert typing_quick_command("fm 虎杯") is None
    # 999 快捷指令：裸发/fm 前缀/连写都发当前群今日群赛文；非整句不截胡。
    for text in ("999", "fm 999", "fm999", "FM999"):
        command = typing_quick_command(text)
        assert command == {"action": "contest_text_send", "contest": "999",
                           "label": "群赛文"}, (text, command)
    for text in ("9999", "第999段", "999字", "我打了999"):
        assert typing_quick_command(text) is None, text


def test_contest_text_send_dispatch():
    import asyncio
    calls, sent = [], []

    class Tools:
        def execute(self, name, args, ctx):
            calls.append((name, args))
            return {"ok": True, "message_id": "1"}

    async def send(message):
        sent.append(message)
        return "2"

    ctx = {"conv_key": "qq_group_776227233", "chat_kind": "group",
           "chat_id": "776227233", "sender_id": "1", "typing_quick": True}
    asyncio.run(dispatch_typing_quick(
        Tools(), {"action": "contest_text_send", "contest": "999", "label": "群赛文"},
        ctx, send))
    # 只调 live_contest_text 取当前群今日正文，工具层已发，不补话、不随机抽文。
    assert calls == [("typing_domain", {"action": "live_contest_text", "query": "999"})]
    assert sent == []

    # 取不到明说，不顶替。
    class FailTools:
        def execute(self, name, args, ctx):
            return {"ok": False, "error": "公开赛事网站当前没有返回这一天的赛文正文。"}

    asyncio.run(dispatch_typing_quick(
        FailTools(), {"action": "contest_text_send", "contest": "999", "label": "群赛文"},
        ctx, send))
    assert sent and "没发出来" in sent[-1]


def test_unsupported_group_rank_explains_reason():
    unsupported = validate({"kind": "group_rank", "group_name": "五林风"}, "fm 五林风群赛文成绩")
    assert unsupported["needs_clarification"] is True
    assert "五林风" in unsupported["question"]
    assert "暂未接入" in unsupported["question"]
    assert "梦幻打字阁" in unsupported["question"]
    assert "把群名说全一点" not in unsupported["question"]

    guessed = validate({"kind": "group_rank", "group_name": "瞎猜的群"}, "排行榜")
    assert guessed["needs_clarification"] is True
    assert "梦幻打字阁" in guessed["question"]
    assert "本群排行榜" in guessed["question"]


def test_live_contest_default_999_and_contest_score_bypasses_lock(tmp_path, monkeypatch):
    import asyncio
    from contextlib import asynccontextmanager
    from fmbot.config import BotConfig, CredentialVault
    from fmbot.skill_forge import SkillForge
    from fmbot.store import StateStore
    from fmbot.tools import ToolRegistry

    # 1. group live_contest_text without query/contest defaults to 999 for current group
    cfg = BotConfig(domain_url="http://127.0.0.1:9")
    store = StateStore(tmp_path / "fmbot.db")
    tools = ToolRegistry(cfg, CredentialVault(), store, SkillForge(tmp_path / "skills", tmp_path / "ws"))
    seen_urls = []

    class _Resp:
        def __init__(self, payload):
            import json
            self._b = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        def read(self, _n=-1):
            return self._b
        def __enter__(self):
            return self
        def __exit__(self, *_a):
            return False

    monkeypatch.setattr("fmbot.tools.urlopen", lambda req, timeout=10.0: (seen_urls.append(req.full_url), _Resp({"status": "ok", "date": "2026-12-26", "source": "梦幻打字阁", "title": "第3830期", "content": "测试赛文正文内容", "word_number": 8}))[1])
    monkeypatch.setattr(tools, "group_capability_enabled", lambda *_a: True)
    monkeypatch.setattr(tools, "_typing_transport_available", lambda _ctx: True)
    sent_msgs = []
    monkeypatch.setattr(tools, "_deliver_typing_tool", lambda act, res, ctx, _cb: (sent_msgs.append(res["message"]), {"ok": True})[1])

    out = tools.execute("typing_domain", {"action": "live_contest_text"}, ctx={"source": "qq", "chat_kind": "group", "chat_id": "776227233", "conv_key": "qq_group_776227233"})
    assert out["ok"] is True
    assert any("source=776227233" in u for u in seen_urls), seen_urls
    assert sent_msgs and "第999段" in sent_msgs[0]

    # 2. contest score (999) bypasses store.group_run lock, normal score still acquires it
    lock_calls = []

    class _FakeStore:
        @asynccontextmanager
        async def group_run(self, key):
            lock_calls.append(key)
            yield

        @asynccontextmanager
        async def typing_run(self, key):
            lock_calls.append(key)
            yield

    class _FakeTools:
        def __init__(self):
            self.store = _FakeStore()
        def execute(self, name, args, ctx):
            return {"ok": True, "status": "ignored"}

    async def _send(_m):
        return "1"

    ctx = {"conv_key": "qq_group_776227233", "chat_kind": "group", "chat_id": "776227233", "sender_id": "1", "typing_quick": True}
    asyncio.run(dispatch_typing_quick(_FakeTools(), {"action": "library_score", "text": "第999段 速度190 击键8.0 码长2.5 键准99% 字数100"}, ctx, _send))
    assert lock_calls == [], lock_calls

    asyncio.run(dispatch_typing_quick(_FakeTools(), {"action": "library_score", "text": "第12段 速度190 击键8.0 码长2.5 键准99% 字数100"}, ctx, _send))
    assert lock_calls == ["qq_group_776227233"], lock_calls
