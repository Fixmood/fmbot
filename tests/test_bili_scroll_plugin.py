"""B站巡航插件假事件测试：网关/模型全假，不真点赞收藏评论、不发群消息。"""
import importlib.util
import json
import pathlib
import time

import pytest

_spec = importlib.util.spec_from_file_location(
    "bili_scroll_main",
    pathlib.Path(__file__).parent.parent / "plugins/bili-scroll/main.py")
bili_main = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(bili_main)


class FakeCtx:
    def __init__(self, data_dir, services, config=None):
        self.config = config or {"persona_label": "FM"}
        self.data_dir = data_dir
        self.services = services
        self.kv = None

    def log(self, msg):
        pass


class FakeGateway:
    """原始平台动作假网关：记录调用，绝不真发。"""

    def __init__(self, score_video=None):
        self.calls = []
        self.hot_videos = [
            {"bvid": "BV1fake00001", "url": "https://www.bilibili.com/video/BV1fake00001",
             "title": "鬼畜全明星大合集", "author": "UP甲", "tname": "鬼畜",
             "view": 900000, "like": 50000, "rcmd_reason": ""},
            {"bvid": "BV1fake00002", "url": "https://www.bilibili.com/video/BV1fake00002",
             "title": "平平无奇的日常", "author": "UP乙", "tname": "日常",
             "view": 1000, "like": 10, "rcmd_reason": ""},
        ]
        self.comment_code = 0
        self.like_code = 0

    def __call__(self, action, params, timeout_s=22.0):
        self.calls.append((action, dict(params or {})))
        if action == "nav_status":
            return {"ok": True, "logged_in": True, "nickname": "FM小号"}
        if action == "write_auth":
            return {"ok": True, "logged_in": True, "has_csrf": True}
        if action == "hot":
            return {"ok": True, "videos": list(self.hot_videos)}
        if action == "search":
            return {"ok": True, "videos": [
                {"bvid": "BV1fake00003", "url": "https://www.bilibili.com/video/BV1fake00003",
                 "title": "画像搜索来的", "author": "UP丙", "play": 5000,
                 "duration": "3:00", "desc": ""}]}
        if action == "following_feed":
            return {"ok": True, "items": [
                {"bvid": "BV1fake00004", "title": "关注更新一条", "author": "UP丁"}]}
        if action == "inspect":
            bvid = str(params.get("target") or "")
            return {"ok": True, "bvid": bvid, "aid": 12345,
                    "url": f"https://www.bilibili.com/video/{bvid}",
                    "title": "鬼畜全明星大合集", "author": "UP甲", "tname": "鬼畜",
                    "duration": 180, "desc": "简介", "stat": {"view": 900000, "like": 50000},
                    "comments": ["@网友(9赞): 笑死"], "danmaku": ["前方高能"],
                    "subtitle": "字幕摘录", "cover_b64": ""}
        if action == "resolve_video":
            return {"ok": True, "bvid": str(params.get("target") or ""),
                    "aid": 12345, "title": "鬼畜全明星大合集"}
        if action == "post_comment":
            return {"code": self.comment_code, "message": "", "rpid": 777}
        if action == "post_dynamic":
            return {"code": 0, "message": "", "dyn_id": "999"}
        if action in ("like", "fav"):
            return {"code": self.like_code, "message": ""}
        if action == "send_qq_group":
            return {"ok": True}
        if action == "bangumi_search":
            return {"ok": True, "results": [
                {"season_id": 111, "media_id": 222, "title": "测试番", "cover": "",
                 "score": 9.1, "areas": "日本", "styles": "治愈", "desc": ""},
                {"season_id": 333, "media_id": 444, "title": "低分番", "cover": "",
                 "score": 6.0, "areas": "日本", "styles": "", "desc": ""}]}
        if action == "bangumi_season":
            return {"ok": True, "season": {
                "media_id": 222, "title": "测试番", "cover": "", "evaluate": "简介",
                "rating": {"score": 9.1}, "total": 12,
                "new_ep": {"title": "3", "id": 3003, "desc": "更新"},
                "episodes": [
                    {"id": 3001, "title": "1", "long_title": "第一话",
                     "bvid": "BV1ep0000001", "aid": 1, "cid": 11, "share_url": ""},
                    {"id": 3002, "title": "2", "long_title": "第二话",
                     "bvid": "BV1ep0000002", "aid": 2, "cid": 22, "share_url": ""}]}}
        if action == "bangumi_timeline":
            return {"ok": True, "days": []}
        if action == "episode_materials":
            return {"ok": True, "subtitle": "", "comments": ["@网友: 好看"],
                    "danmaku": ["泪目"]}
        return {"ok": False, "error": f"unknown {action}"}

    def actions(self):
        return [a for a, _ in self.calls]


def fake_model(score=9.0):
    def _model(system, user, timeout_s=28.0, cover_b64=""):
        if "打分" in user:
            return json.dumps({"score": score, "mood": "兴奋",
                               "pick_reason": "正中口味", "tags": ["鬼畜", "全明星"]},
                              ensure_ascii=False)
        if "评论区" in system:
            return "这个转场我能笑一年，UP主是懂剪辑的"
        if "观后感" in user:
            return "这一话看得心里软乎乎的，节奏拿捏得刚好。"
        if "周记" in user:
            return "这周刷了不少，最上头的是鬼畜全明星。"
        return "这条太上头了，笑得我停不下来"
    return _model


def make_plugin(tmp_path, gateway=None, model=None, cfg_patch=None):
    gw = gateway or FakeGateway()
    plugin = bili_main.setup(FakeCtx(
        tmp_path, {"bili_gateway": gw, "model_text": model or fake_model()}))
    base = {"enabled": True, "interval_min": 30, "count": 1,
            "write_enabled": True, "auto_comment_enabled": True,
            "auto_comment_daily_limit": 3, "write_daily_limit": 10,
            "like_daily_limit": 5, "fav_daily_limit": 3,
            "auto_share_enabled": False, "auto_share_group_id": ""}
    base.update(cfg_patch or {})
    plugin._save_cfg(base)
    return plugin, gw


def test_route_pass_and_no_gateway_no_schedule(tmp_path):
    plugin = bili_main.setup(FakeCtx(tmp_path, {}))
    assert plugin.route(object()).action == "pass"
    import asyncio
    asyncio.run(plugin.on_schedule())  # 没注入网关不干活、不报错


def test_cruise_high_score_like_fav_comment_and_share_off(tmp_path):
    plugin, gw = make_plugin(tmp_path)
    res = plugin.run_cruise_once(reason="schedule")
    assert res["ok"] and res["count"] == 1
    acts = gw.actions()
    assert "hot" in acts and "following_feed" in acts  # 候选池三来源
    assert acts.count("like") == 1 and acts.count("fav") == 1  # 高分>=8
    assert acts.count("post_comment") == 1  # 分数>=5 且限额内
    assert "send_qq_group" not in acts  # auto_share 关，绝不发群
    recs = plugin._load_records()
    assert len(recs) == 1 and recs[0]["score"] == 9.0 and recs[0]["mood"] == "兴奋"
    assert recs[0]["pick_reason"] == "正中口味" and recs[0]["liked"] and recs[0]["faved"]
    assert recs[0]["posted_reply"]
    cfg = plugin._load_cfg()
    assert cfg["like_count_today"] == 1 and cfg["fav_count_today"] == 1
    assert cfg["auto_comment_count_today"] == 1 and cfg["auto_share_enabled"] is False
    prof = plugin.load_profile()
    assert prof["scored_count"] >= 1
    # 防重：同一视频再点赞直接跳过，不再调网关（先清 60 秒冷却，原逻辑冷却在防重前）
    plugin._save_cfg({"last_like_at": 0.0})
    again = plugin.like_or_fav("like", recs[0]["bvid"], source="auto")
    assert again.get("skipped") and gw.actions().count("like") == 1


def test_cruise_low_score_no_comment_no_like(tmp_path):
    plugin, gw = make_plugin(tmp_path, model=fake_model(score=3.0))
    res = plugin.run_cruise_once(reason="schedule")
    assert res["ok"]
    acts = gw.actions()
    assert "like" not in acts and "fav" not in acts and "post_comment" not in acts


def test_like_daily_limit_and_cooldown(tmp_path):
    plugin, gw = make_plugin(tmp_path, cfg_patch={"like_daily_limit": 1})
    plugin.like_or_fav("like", "BV1fake00001", source="admin")
    with pytest.raises(RuntimeError):
        plugin.like_or_fav("like", "BV1fake00002", source="admin")
    assert gw.actions().count("like") == 1


def test_comment_risk_code_ledger(tmp_path):
    gw = FakeGateway()
    gw.comment_code = -352
    plugin, _ = make_plugin(tmp_path, gateway=gw)
    with pytest.raises(RuntimeError):
        plugin.post_comment("BV1fake00001", "测试评论", source="admin")
    acts = plugin._load_actions()
    assert acts and acts[0]["kind"] == "comment" and acts[0]["ok"] is False


def test_bangumi_watch_degrades_without_subtitle(tmp_path):
    plugin, gw = make_plugin(tmp_path)
    added = plugin.bangumi_add(111)
    assert added["ok"] and added["item"]["title"] == "测试番"
    assert plugin.bangumi_add(111).get("skipped")  # 防重
    watched = plugin.bangumi_watch(111)
    entry = watched["entry"]
    assert entry["has_subtitle"] is False
    assert "降级" in entry["based_on"]  # 字幕空降级热评弹幕并标注
    assert entry["review"]
    # 高分自动追：已追的跳过、低分不追
    pick = plugin.bangumi_auto_pick("治愈")
    assert pick.get("skipped")


def test_weekly_idempotent_and_share_preview_dry(tmp_path):
    plugin, gw = make_plugin(tmp_path)
    plugin.run_cruise_once(reason="manual_trigger")
    first = plugin.generate_weekly(force=False)
    assert first["ok"] and first["entry"]["content"]
    second = plugin.generate_weekly(force=False)
    assert second.get("skipped")  # 本周已生成不重复
    preview = plugin.share_preview()
    assert preview["dry_run"] is True and preview["would_send"] is False
    assert preview["auto_share_enabled"] is False
    assert "send_qq_group" not in gw.actions()


def test_profile_manual_edit_and_handle_dispatch(tmp_path):
    plugin, gw = make_plugin(tmp_path)
    out = plugin.handle("profile_save", {"summary": "手改画像",
                                         "like_keywords": "鬼畜,全明星"})
    assert out["profile"]["summary"] == "手改画像"
    assert out["profile"]["weights"]["keyword"]["鬼畜"] == 2.0
    assert plugin.handle("status")["ok"]
    assert plugin.handle("auto_config_get")["auto_share_enabled"] is False
    hist = plugin.handle("history", {"limit": 5})
    assert hist["ok"] and "stats" in hist
    with pytest.raises(ValueError):
        plugin.handle("nope", {})


def test_existing_data_files_untouched_shape(tmp_path):
    # 既有数据目录形状：records/actions/profile/bangumi/weekly 原样读
    (tmp_path / "history").mkdir()
    (tmp_path / "history" / "records.json").write_text(json.dumps(
        [{"id": "bili_1", "bvid": "BV1old000001", "title": "旧足迹",
          "ts": time.time(), "date_str": bili_main._today_str(), "source": "auto",
          "score": 8.5, "mood": "开心", "cover_file": ""}]), encoding="utf-8")
    (tmp_path / "history" / "actions.json").write_text("[]", encoding="utf-8")
    (tmp_path / "bangumi.json").write_text(json.dumps({"items": [
        {"season_id": 111, "title": "旧追番", "memory": []}]}), encoding="utf-8")
    (tmp_path / "weekly.json").write_text(json.dumps({"items": [
        {"week_key": "2026-W51", "share_text": "旧分享"}]}), encoding="utf-8")
    plugin, _ = make_plugin(tmp_path)
    st = plugin.status()
    assert st["records"] == 1 and st["bangumi"] == 1 and st["weekly"] == 1
    assert plugin.share_preview()["share_text"] == "旧分享"
