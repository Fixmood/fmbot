"""群日报插件假事件测试：归档/模型/存档/账本全假，不真生成、不发群消息。"""
import asyncio
import importlib.util
import json
import pathlib
from datetime import datetime, timedelta, timezone

_spec = importlib.util.spec_from_file_location(
    "group_daily_main",
    pathlib.Path(__file__).parent.parent / "plugins/group-daily/main.py")
gd = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gd)

TZ = timezone(timedelta(hours=8))
BASE_TS = datetime(2026, 12, 21, 10, 0, tzinfo=TZ).timestamp()


def rows(n, start=0):
    return [{"occurred_at": BASE_TS + i * 60, "sender_id": str(1000 + i),
             "sender_name": f"群友{i}", "text": f"聊聊第{i}个话题，内容足够长"}
            for i in range(start, start + n)]


class FakeCtx:
    def __init__(self, services, config=None):
        self.config = config or {}
        self.services = services
        self.kv = None
        self.data_dir = pathlib.Path("/tmp")

    def log(self, msg):
        pass


class FakeGateway:
    def __init__(self, groups=None, primary=None, fallback=None, state=None):
        self.calls = []
        self.groups = groups if groups is not None else [
            {"group_id": "111", "group_name": "甲群", "existing": None, "rows": rows(8)},
            {"group_id": "222", "group_name": "乙群", "existing": None, "rows": rows(6, 100)},
            {"group_id": "333", "group_name": "丙群", "existing": None, "rows": rows(3, 200)},
            {"group_id": "444", "group_name": "丁群", "existing": None, "rows": rows(7, 300)},
        ]
        self.primary = primary
        self.fallback = fallback
        self.state = state or {"date": "", "at": ""}
        self.saved = []

    def __call__(self, action, params, timeout_s=30.0):
        self.calls.append((action, dict(params or {})))
        if action == "day_groups":
            gid = str(params.get("group_id") or "")
            groups = self.groups
            resolved = ""
            if gid:
                hit = [g for g in groups if g["group_id"] == gid]
                if hit:
                    groups, resolved = hit, gid
            return {"ok": True, "date": params.get("date") or "2026-12-21",
                    "group_id": resolved, "groups": groups}
        if action == "model":
            stage = params.get("stage")
            fn = self.primary if stage == "primary" else self.fallback
            if fn is not None:
                return fn(params)
            return {"ok": True, "model": f"fake/{stage}",
                    "content": json.dumps({"summary": "今天聊得很热闹。",
                                            "topics": ["话题一"], "pending": []},
                                           ensure_ascii=False)}
        if action == "save":
            self.saved.append(dict(params))
            return {"ok": True, "digest": {
                "group_id": params["group_id"], "group_name": params["group_name"],
                "summary": params["summary"], "topics": params["topics"],
                "pending": params["pending"], "msg_count": params["msg_count"],
                "char_count": params["char_count"], "model": params["model"],
                "created_at": BASE_TS, "verified": True}}
        if action == "auto_state":
            return {"ok": True, **self.state}
        if action == "auto_mark":
            self.state = {"date": params["date"], "at": params["at"]}
            return {"ok": True, **self.state}
        return {"ok": False, "error": f"unknown {action}"}

    def actions(self):
        return [a for a, _ in self.calls]


def make(gw=None, config=None):
    gw = gw or FakeGateway()
    return gd.setup(FakeCtx({"digest_gateway": gw}, config)), gw


def test_no_gateway_no_schedule():
    plugin = gd.setup(FakeCtx({}))
    assert plugin.route(object()).action == "pass"
    asyncio.run(plugin.on_schedule())


def test_generate_top3_and_min_lines_skip():
    plugin, gw = make()
    res = plugin.generate({"date": "2026-12-21"})
    assert res["ok"] and res["date"] == "2026-12-21"
    # Top3 = 甲(8) 丁(7) 乙(6)；丙(3) 不在 Top3
    assert [d["group_id"] for d in res["digests"]] == ["111", "444", "222"]
    assert [s["msg_count"] for s in gw.saved] == [8, 7, 6]
    assert all(s["model"] == "fake/primary" for s in gw.saved)


def test_existing_not_overwritten_unless_force():
    existing = {"group_id": "111", "group_name": "甲群", "summary": "旧摘要",
                "topics": [], "pending": [], "msg_count": 8, "char_count": 10,
                "model": "old", "created_at": BASE_TS, "verified": True}
    gw = FakeGateway(groups=[{"group_id": "111", "group_name": "甲群",
                               "existing": existing, "rows": rows(8)}])
    plugin, gw = make(gw)
    res = plugin.generate({"date": "2026-12-21", "group_id": "111"})
    assert res["digests"] == [existing] and gw.saved == []
    assert "model" not in gw.actions()
    res2 = plugin.generate({"date": "2026-12-21", "group_id": "111", "force": True})
    assert res2["digests"][0]["summary"] == "今天聊得很热闹。" and len(gw.saved) == 1


def test_primary_empty_or_fail_falls_back():
    def empty(params):
        return {"ok": True, "model": "fake/primary",
                "content": json.dumps({"summary": "", "topics": [], "pending": []})}
    plugin, gw = make(FakeGateway(primary=empty))
    res = plugin.generate({"date": "2026-12-21", "group_id": "111"})
    assert gw.saved[0]["model"] == "fake/fallback"
    assert res["count"] == 1

    def boom(params):
        raise RuntimeError("primary down")
    plugin2, gw2 = make(FakeGateway(primary=boom))
    plugin2.generate({"date": "2026-12-21", "group_id": "111"})
    assert gw2.saved[0]["model"] == "fake/fallback"


def test_select_lines_filter_and_sampling():
    long_contest = {"occurred_at": BASE_TS, "sender_id": "9", "sender_name": "甲",
                    "text": "赛文" + "长" * 200}
    lines, chars = gd.select_lines([long_contest] + rows(6), TZ)
    assert len(lines) == 6 and all("赛文" not in ln for ln in lines)
    many, _ = gd.select_lines(rows(160), TZ)
    assert len(many) == 100
    assert "第159个话题" in many[-1]


def test_auto_window_and_ledger():
    plugin, gw = make()
    at = lambda h, m: datetime(2026, 12, 21, h, m, tzinfo=TZ)
    assert plugin.auto_target(at(23, 58)) is None
    assert plugin.auto_target(at(23, 59)) == "2026-12-21"
    assert plugin.auto_target(datetime(2026, 12, 22, 0, 30, tzinfo=TZ)) == "2026-12-21"
    assert plugin.auto_target(datetime(2026, 12, 22, 0, 31, tzinfo=TZ)) is None
    res = plugin.run_auto_once(at(23, 59))
    assert res["date"] == "2026-12-21" and gw.state["date"] == "2026-12-21"
    calls = len(gw.calls)
    res2 = plugin.run_auto_once(datetime(2026, 12, 22, 0, 10, tzinfo=TZ))
    assert res2["skipped"] == "already_done"
    assert "save" not in [a for a, _ in gw.calls[calls:]]


def test_parse_digest_truncates():
    parsed = gd.parse_digest("```json\n" + json.dumps(
        {"summary": "摘" * 500, "topics": ["题" * 80] * 9,
         "pending": ["待" * 100] * 9}, ensure_ascii=False) + "\n```")
    assert len(parsed["summary"]) == 400
    assert len(parsed["topics"]) == 6 and len(parsed["topics"][0]) == 60
    assert len(parsed["pending"]) == 4 and len(parsed["pending"][0]) == 80
