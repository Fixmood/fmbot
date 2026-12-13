"""FM 行为后台管理测试：假会话/假时钟/临时图库，绝不真发消息。"""
import asyncio
import sqlite3
import time

import pytest

from fmbot import onebot
from fmbot.behavior_admin import BehaviorError, behavior_block_reason, handle
from fmbot.chat_background import ChatBackground
from fmbot.chat_commands import registered_trigger
from fmbot.config import BotConfig, CredentialVault
from fmbot.persona import build_persona_context
from fmbot.react import ReactEngine
from fmbot.skill_forge import SkillForge
from fmbot.store import StateStore
from fmbot.tools import ToolRegistry

GID = "90001"


def make(tmp_path):
    cfg = BotConfig(bot_qq="10000", owner_ids=["20001"], active_groups=[GID],
                    active_users=["20001", "20002"], group_gate_enabled=False)
    cfg.memory_dir = str(tmp_path / "memory")
    legacy_db = tmp_path / "legacy.sqlite3"
    with sqlite3.connect(legacy_db) as conn:
        conn.execute("CREATE TABLE media_files (file_id TEXT PRIMARY KEY, digest TEXT,"
                     " mime_type TEXT, path TEXT, size_bytes INTEGER,"
                     " created_at_unix INTEGER, last_used_at_unix INTEGER)")
    cfg.legacy_db_path = str(legacy_db)
    cfg.legacy_media_root = str(tmp_path / "legacy")
    store = StateStore(tmp_path / "state.db")
    return cfg, store


def make_ob(tmp_path, monkeypatch):
    cfg, store = make(tmp_path)
    vault = CredentialVault()
    tools = ToolRegistry(cfg, vault, store, SkillForge(tmp_path / "skills", tmp_path / "work"))
    react = ReactEngine(cfg, vault, store, None, tools)
    ob = onebot.OneBotClient(cfg, vault, react)
    monkeypatch.setattr(onebot, "report_domain_event", lambda *a: None)
    return cfg, store, ob


def group_evt(text, sender=20002, mid=1):
    return {"post_type": "message", "message_type": "group", "group_id": int(GID),
            "user_id": sender, "raw_message": text, "message_id": mid}


def test_trigger_and_style_take_effect_without_restart(tmp_path):
    cfg, store = make(tmp_path)
    room = f"qq_group_{GID}"
    assert registered_trigger(store, room, "小白在吗") is None
    res = handle(store, cfg, "group",
                 {"group_id": GID, "triggers": ["小白"], "style": "说话像海盗，句尾加呀"}, {})
    assert res["group"]["triggers"] == ["小白"] and res["group"]["has_own_style"]
    # 同一进程、同一 store：下一条模拟事件即命中新触发词与新风格
    assert registered_trigger(store, room, "小白在吗") == "在吗"
    ctx = build_persona_context(cfg, "group", GID, "20002", "hi", False)
    assert "说话像海盗" in ctx
    # 清空风格回退默认；触发词清空后不再命中
    handle(store, cfg, "group", {"group_id": GID, "triggers": [], "clear_style": True}, {})
    assert registered_trigger(store, room, "小白在吗") is None
    assert "说话像海盗" not in build_persona_context(cfg, "group", GID, "20002", "hi", False)
    with pytest.raises(BehaviorError):
        handle(store, cfg, "group", {"group_id": GID, "triggers": ["x"]}, {})
    with pytest.raises(BehaviorError):
        handle(store, cfg, "group", {"group_id": "abc", "style": "s"}, {})


def test_sensitive_and_blacklist_block_simulated_events(tmp_path, monkeypatch):
    cfg, store, ob = make_ob(tmp_path, monkeypatch)
    handle(store, cfg, "sensitive", {"action": "add", "word": "违禁 词"}, {})
    handle(store, cfg, "blacklist", {"action": "add", "user_id": "20003", "note": "刷屏"}, {})
    # 敏感词命中（忽略空格）→ 静默忽略；正常消息照常处理
    assert not ob._should_handle(group_evt("fm 违禁词测试", mid=1))[0]
    assert ob._should_handle(group_evt("fm 你好", mid=2))[0]
    # 黑名单成员即使 @FM 也不响应；移出后恢复
    assert not ob._should_handle(group_evt("fm 你好", sender=20003, mid=3))[0]
    handle(store, cfg, "blacklist", {"action": "remove", "user_id": "20003"}, {})
    assert ob._should_handle(group_evt("fm 你好", sender=20003, mid=4))[0]
    # 主人豁免敏感词，且不能被拉黑
    assert ob._should_handle(group_evt("fm 违禁词", sender=20001, mid=5))[0]
    assert behavior_block_reason(store, "20001", "违禁词", is_owner=True) == ""
    with pytest.raises(BehaviorError):
        handle(store, cfg, "blacklist", {"action": "add", "user_id": "20001"}, {})
    # 删除敏感词后恢复
    handle(store, cfg, "sensitive", {"action": "remove", "word": "违禁 词"}, {})
    assert ob._should_handle(group_evt("fm 违禁词测试", mid=6))[0]


def test_scheduled_message_fake_clock_and_daily_repeat(tmp_path):
    cfg, store = make(tmp_path)
    now = [time.time()]
    res = handle(store, cfg, "schedule",
                 {"action": "create", "group_id": GID, "text": "开会啦",
                  "due_at": now[0] + 60, "repeat": "daily"}, {})
    sid = res["schedule"]["id"]
    with pytest.raises(BehaviorError):  # 过去时间拒绝
        handle(store, cfg, "schedule",
               {"action": "create", "group_id": GID, "text": "x", "due_at": now[0] - 3600}, {})

    bg = ChatBackground.__new__(ChatBackground)
    bg.cfg, bg.store, bg.clock = cfg, store, lambda: now[0]
    bg.mx = type("M", (), {"is_claimed_room": lambda self, r: False})()
    sent = []

    async def fake_send(room, text, txn):
        sent.append((room, text))
        return "sent"
    bg.send = fake_send

    asyncio.run(bg.deliver_due())          # 未到点不发
    assert sent == []
    now[0] += 61
    asyncio.run(bg.deliver_due())          # 到点原样发送（无「提醒｜」前缀）
    assert sent == [(f"qq_group_{GID}", "开会啦")]
    rows = store.admin_schedules()         # daily 自动顺延到明天
    assert len(rows) == 1 and rows[0]["due_at"] > now[0] + 80000
    # 取消后不再发送
    handle(store, cfg, "schedule", {"action": "delete", "id": sid}, {})
    now[0] += 90000
    asyncio.run(bg.deliver_due())
    assert len(sent) == 1 and store.admin_schedules() == []


def test_saved_image_gallery_fake_data(tmp_path):
    cfg, store = make(tmp_path)
    kw = "临时测试词D"
    for i in (1, 2):
        assert store.add_saved_image(kw, f"media:fm_archive_{i:064d}", f"{i:064d}",
                                     f"qq_group_{GID}", "20002", "1")
    assert store.add_saved_image("临时目标词D", f"media:fm_archive_{1:064d}", f"{1:064d}",
                                 f"qq_group_{GID}", "20002", "2")
    gallery = {g["keyword"]: g for g in store.saved_images_admin()}
    assert gallery[kw]["count"] == 2
    assert gallery[kw]["images"][0]["src"].startswith("/api/v2/media?id=fm_archive_")
    # 删除必须 confirm
    img_id = gallery[kw]["images"][1]["id"]
    with pytest.raises(BehaviorError):
        handle(store, cfg, "saved-images", {"action": "delete", "id": img_id}, {})
    res = handle(store, cfg, "saved-images",
                 {"action": "delete", "id": img_id, "confirm": True}, {})
    assert res["deleted"]["id"] == img_id
    # 改名合并：同图已在目标词下 → 合并去重，旧词消失
    res = handle(store, cfg, "saved-images",
                 {"action": "rename_keyword", "keyword": kw, "new_keyword": "临时目标词D"}, {})
    assert res["merged_duplicates"] == 1 and store.saved_images(kw) == []
    assert len(store.saved_images("临时目标词D")) == 1
    # 清理临时假数据
    handle(store, cfg, "saved-images",
           {"action": "delete_keyword", "keyword": "临时目标词D", "confirm": True}, {})
    assert store.saved_images_admin() == []


def test_overview_shape(tmp_path):
    cfg, store = make(tmp_path)
    store.set_kv(f"group_registry:{GID}", '{"name": "测试群", "active": true}')
    data = handle(store, cfg, "overview", None, {"group_id": [GID]})
    assert data["ok"] and data["group"]["group_id"] == GID
    assert data["groups"][0]["name"] == "测试群"
    assert data["sensitive_words"] == [] and data["schedules"] == []
