"""QQ空间插件假事件测试：网关/文案/生图全假，不真发。"""
import importlib.util
import json
import pathlib
import time

_spec = importlib.util.spec_from_file_location(
    "qzone_main", pathlib.Path(__file__).parent.parent / "plugins/qzone/main.py")
qzone_main = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(qzone_main)


import pytest


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    monkeypatch.setattr(qzone_main.time, "sleep", lambda s: None)


class FakeCtx:
    def __init__(self, data_dir, services, config=None):
        self.config = config or {"persona_label": "FM（20岁左右女生）",
                                 "image_url_base": "http://img.test/qzone/img/"}
        self.data_dir = data_dir
        self.services = services
        self.kv = None

    def log(self, msg):
        pass


class FakeGateway:
    def __init__(self):
        self.calls = []
        self.msglist = []
        self.send_result = {"status": "ok", "retcode": 0, "data": {"tid": "tid-1"}}
        self.detail_result = {"status": "failed", "message": "unknown action"}
        self.feeds = []

    def __call__(self, action, params, timeout_s=22.0):
        self.calls.append((action, dict(params or {})))
        if action == "send_qzone_msg":
            return dict(self.send_result)
        if action == "get_qzone_msg_list":
            return {"status": "ok", "retcode": 0,
                    "data": {"msglist": list(self.msglist), "total": len(self.msglist)}}
        if action == "get_qzone_msg_detail":
            return dict(self.detail_result)
        if action == "get_qzone_feeds":
            return {"status": "ok", "retcode": 0, "data": {"feeds": list(self.feeds)}}
        if action == "get_login_info":
            return {"status": "ok", "retcode": 0, "data": {"user_id": 10000}}
        return {"status": "ok", "retcode": 0, "data": {}}

    def actions(self):
        return [a for a, _ in self.calls]


def make_plugin(tmp_path, gateway=None, copy_chat=None):
    gateway = gateway or FakeGateway()
    services = {
        "qzone_gateway": gateway,
        "copy_chat": copy_chat or (lambda prompt, timeout_s=45.0, agy=False:
                                   '{"content":"在街角吃小笼包，香迷糊了","scene_en":"cozy diner table"}'),
        "draw_image": lambda prompt, persona=False: ("", "http://img.test/gen.jpg"),
        "resolve_image": lambda ref: (b"\xff\xd8\xff" + b"x" * 1000, "jpg"),
        "life_context": lambda: {"world": {"city": "大理", "road": "人民路",
                                           "meal_info": {"food_name": "小笼包",
                                                         "food_en": "xiaolongbao"}},
                                 "bili_titles": []},
    }
    return qzone_main.setup(FakeCtx(tmp_path, services)), gateway


def test_auto_publish_happy_and_ledger(tmp_path):
    plugin, gw = make_plugin(tmp_path)
    res = plugin.publish(content="早起吃小笼包", with_selfie=True,
                         scene_prompt="cozy diner", source="auto", slot="morning")
    assert res["ok"] and res["tid"] == "tid-1"
    assert gw.actions().count("send_qzone_msg") == 1
    hist = json.loads((tmp_path / "history.json").read_text())
    assert hist[0]["slot"] == "morning" and hist[0]["source"] == "auto"
    assert hist[0]["image_url"].startswith("http://img.test/qzone/img/")
    attempts = json.loads((tmp_path / "attempts.json").read_text())
    assert attempts[-1]["status"] == "ok"
    # same slot again -> hard cap slot_done, no second send
    res2 = plugin.publish(content="另一条", source="auto", slot="morning")
    assert res2.get("skipped") and res2["reason"] == "slot_done"
    assert gw.actions().count("send_qzone_msg") == 1


def test_uncertain_locks_slot_no_retry(tmp_path):
    gw = FakeGateway()
    gw.send_result = {"status": "failed", "message": "socket hang up"}
    plugin, gw = make_plugin(tmp_path, gw)
    res = plugin.publish(content="晚饭红糖糍粑", source="auto", slot="dinner")
    assert not res["ok"]
    attempts = json.loads((tmp_path / "attempts.json").read_text())
    assert attempts[-1]["status"] == "uncertain"
    assert plugin._qzone_slot_locked("dinner")
    res2 = plugin.publish(content="换个文案再发晚饭", source="auto", slot="dinner")
    assert res2.get("skipped") and res2["reason"] == "slot_uncertain_locked"
    assert gw.actions().count("send_qzone_msg") == 1


def test_login_fail_cooldown_and_attempt(tmp_path):
    gw = FakeGateway()
    gw.send_result = {"status": "failed", "message": "code=-3000 请先登录空间"}
    plugin, gw = make_plugin(tmp_path, gw)
    res = plugin.publish(content="睡前碎碎念", source="auto", slot="sleep")
    assert not res["ok"]
    attempts = json.loads((tmp_path / "attempts.json").read_text())
    assert attempts[-1]["status"] == "failed_login"
    assert not plugin._qzone_slot_locked("sleep")  # login fail may retry after cooldown
    res2 = plugin.publish(content="睡前碎碎念2", source="owner")
    assert res2.get("cooldown") and gw.actions().count("send_qzone_msg") == 1


def test_presend_same_topic_dedupe(tmp_path):
    gw = FakeGateway()
    gw.msglist = [{"tid": "old-1", "time": time.time(),
                   "content": "傍晚在夜市吃红糖糍粑配竹叶青，晚饭吃得好满足呀"}]
    plugin, gw = make_plugin(tmp_path, gw)
    res = plugin.publish(content="晚饭又去吃红糖糍粑配竹叶青了，夜市这家真好吃",
                         source="auto", slot="dinner")
    assert res["ok"] and res.get("deduped") and res["tid"] == "old-1"
    assert "send_qzone_msg" not in gw.actions()


def test_daily_hard_cap(tmp_path):
    plugin, gw = make_plugin(tmp_path)
    today = plugin._bj_today_str()
    entries = [{"tid": f"t{i}", "content": f"第{i}条", "source": "auto",
                "slot": s, "ugc_right": 1, "created_at": int(time.time())}
               for i, s in enumerate(["morning", "noon", "dinner", "sleep"])]
    (tmp_path / "history.json").write_text(json.dumps(entries))
    cfg = plugin._load_qzone_config()
    assert plugin._qzone_auto_cap_reason(cfg, "", time.time()) == "daily_limit_hard"
    assert cfg["daily_limit"] == 4 and cfg["today_date"] == today


def test_auto_once_force_private_draft_fallback(tmp_path):
    calls = []

    def copy_chat(prompt, timeout_s=45.0, agy=False):
        calls.append(agy)
        if not agy:
            raise RuntimeError("apifuli down")
        return '{"content":"躺上床了晚安啦","scene_en":"cozy bedroom lamp"}'

    plugin, gw = make_plugin(tmp_path, copy_chat=copy_chat)
    res = plugin.auto_once(force=True, ugc_right_override=64)
    assert res["ok"], res
    assert calls == [False, True]  # apifuli first, agy fallback
    send = [p for a, p in gw.calls if a == "send_qzone_msg"][0]
    assert send["ugc_right"] == 64 and "images" in send


def test_interact_count_mode_growth_reply_once(tmp_path):
    gw = FakeGateway()
    now = time.time()
    gw.msglist = [{"tid": "p1", "time": now - 3600, "content": "今天的说说",
                   "comment_num": 1}]
    plugin, gw = make_plugin(tmp_path, gw)
    st = {"baseline_done": True, "detail_unsupported": True, "day": plugin._bj_today_str(),
          "post_snap": {"p1": {"comment_num": 0, "like_count": 0}}, "self_uin": "10000"}
    (tmp_path / "interact_state.json").write_text(json.dumps(st))
    res = plugin.interact_once()
    assert res["ok"] and res["replied"] == 1 and res["mode"] == "count"
    assert gw.actions().count("comment_qzone") == 1
    # second poll: own reply pre-advanced snap, no repeat thanks
    res2 = plugin.interact_once()
    assert res2["replied"] == 0 and gw.actions().count("comment_qzone") == 1


def test_interact_count_mode_old_post_and_cap(tmp_path):
    gw = FakeGateway()
    now = time.time()
    gw.msglist = [{"tid": "old", "time": now - 8 * 86400, "content": "旧说说",
                   "comment_num": 5},
                  {"tid": "p2", "time": now - 3600, "content": "新说说",
                   "comment_num": 3}]
    plugin, gw = make_plugin(tmp_path, gw)
    st = {"baseline_done": True, "detail_unsupported": True, "day": plugin._bj_today_str(),
          "reply_day": 10, "self_uin": "10000",
          "post_snap": {"old": {"comment_num": 0}, "p2": {"comment_num": 0}}}
    (tmp_path / "interact_state.json").write_text(json.dumps(st))
    res = plugin.interact_once()
    assert res["replied"] == 0 and "comment_qzone" not in gw.actions()


def test_interact_detail_reply_likeback_dedupe(tmp_path):
    gw = FakeGateway()
    now = time.time()
    gw.msglist = [{"tid": "p1", "time": now - 3600, "content": "说说正文",
                   "comment_num": 1}]
    gw.detail_result = {"status": "ok", "retcode": 0, "data": {
        "comments": [{"comment_id": "c1", "uin": "20001", "nickname": "小明",
                      "content": "好看！"}],
        "likes": [{"uin": "20002", "nickname": "小红"}], "like_num": 1}}
    plugin, gw = make_plugin(tmp_path, gw)
    st = {"baseline_done": True, "day": plugin._bj_today_str(), "self_uin": "10000"}
    (tmp_path / "interact_state.json").write_text(json.dumps(st))
    res = plugin.interact_once()
    assert res["replied"] == 1 and res["liked_back"] == 1
    comment = [p for a, p in gw.calls if a == "comment_qzone"][0]
    # copy_chat fake returns draft JSON; reply gen sanitizes but keeps @nickname
    assert comment["content"].startswith("@小明 ")
    res2 = plugin.interact_once()
    assert res2["replied"] == 0 and res2["liked_back"] == 0


def test_read_and_manual_interact(tmp_path):
    gw = FakeGateway()
    gw.msglist = [{"tid": "p1", "time": time.time(), "content": "你好空间",
                   "comment_num": 2, "images": [{}]}]
    plugin, gw = make_plugin(tmp_path, gw)
    txt = plugin.read()
    assert "你好空间" in txt and "tid=p1" in txt
    assert plugin.interact_action("like", "p1")["ok"]
    assert plugin.interact_action("comment", "p1", content="回一句")["ok"]
    assert plugin.interact_action("bogus", "p1")["ok"] is False
