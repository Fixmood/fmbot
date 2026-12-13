"""存图/取图（彼方格式）纯规则触发测试：不走模型、不发真实消息。"""
import asyncio
import base64
import sqlite3
import time

from fmbot import onebot
from fmbot.chat_commands import saved_image_command, saved_image_enabled, saved_image_switch_command
from fmbot.config import BotConfig, CredentialVault
from fmbot.react import ReactEngine
from fmbot.skill_forge import SkillForge
from fmbot.store import StateStore
from fmbot.tools import ToolRegistry


def png(tag: int) -> bytes:
    return b"\x89PNG\r\n\x1a\n" + bytes([tag]) * 32


def make_client(tmp_path, monkeypatch):
    cfg = BotConfig(
        bot_qq="10000", owner_ids=["20001"], active_groups=["90001"], active_users=["20001", "20002"],
        group_gate_enabled=False,
    )
    legacy_db = tmp_path / "legacy.sqlite3"
    with sqlite3.connect(legacy_db) as conn:
        conn.execute(
            "CREATE TABLE media_files (file_id TEXT PRIMARY KEY, digest TEXT, mime_type TEXT,"
            " path TEXT, size_bytes INTEGER, created_at_unix INTEGER, last_used_at_unix INTEGER)"
        )
    cfg.legacy_db_path = str(legacy_db)
    cfg.legacy_media_root = str(tmp_path / "legacy")
    vault = CredentialVault()
    store = StateStore(tmp_path / "state.db")
    tools = ToolRegistry(cfg, vault, store, SkillForge(tmp_path / "skills", tmp_path / "work"))
    react = ReactEngine(cfg, vault, store, None, tools)
    ob = onebot.OneBotClient(cfg, vault, react)

    sent = []

    async def send_chunks(kind, target, chunks):
        sent.extend(chunks)

    def no_model(*args, **kwargs):
        raise AssertionError("saved-image commands must not call react.run")

    monkeypatch.setattr(ob, "_send_reply_chunks", send_chunks)
    monkeypatch.setattr(ob, "_archive_room_images", lambda log_id, urls, message_id="": None)
    monkeypatch.setattr(ob.react, "run", no_model)
    monkeypatch.setattr(ob.react.humanlike, "is_enabled", lambda *args: False)
    monkeypatch.setattr(onebot, "report_domain_event", lambda *args: None)
    images = {f"https://img.test/{i}.png": png(i) for i in range(1, 20)}
    monkeypatch.setattr(onebot, "_download_image_bytes", lambda url, timeout_s=6.0: images.get(url, b""))
    return ob, sent


def group_event(text="", sender=20001, group=90001, segments=None, message_id=1):
    evt = {"post_type": "message", "message_type": "group", "group_id": group,
           "user_id": sender, "raw_message": text, "message_id": message_id}
    if segments is not None:
        evt["message"] = segments
    return evt


def image_segment(url):
    return {"type": "image", "data": {"url": url, "file": "x.image"}}


def text_segment(text):
    return {"type": "text", "data": {"text": text}}


def issue(ob, evt):
    ok, body, owner, images = ob._should_handle(evt)
    if ok:
        asyncio.run(ob._dispatch(evt, body, owner, images))
    return ok


def test_saved_image_parse():
    assert saved_image_command("命名猫猫") == ("save", "猫猫", 1)
    assert saved_image_command(" 命名 猫猫 ") == ("save", "猫猫", 1)
    assert saved_image_command("猫猫.jpg") == ("fetch", "猫猫", 1)
    assert saved_image_command("猫猫.JPG*3") == ("fetch", "猫猫", 3)
    assert saved_image_command("猫猫.jpg*99") == ("fetch", "猫猫", 99)
    assert saved_image_command("命名") == ("invalid", "", 0)
    assert saved_image_command("命名a.jpg") == ("invalid", "", 0)
    assert saved_image_command("命名" + "长" * 31) == ("invalid", "", 0)
    assert saved_image_command("命名两 个词") == ("invalid", "", 0)
    # 裸关键词、句子、URL、超长词都不触发
    assert saved_image_command("猫猫") is None
    assert saved_image_command("看看这个 猫猫.jpg") is None
    assert saved_image_command("https://x.test/cat.jpg") is None
    assert saved_image_command("长" * 31 + ".jpg") is None
    assert saved_image_command(".jpg") is None
    assert saved_image_command("a.jpg.jpg") is None


def test_save_same_message_fetch_and_duplicate(tmp_path, monkeypatch):
    ob, sent = make_client(tmp_path, monkeypatch)
    evt = group_event(segments=[image_segment("https://img.test/1.png"), text_segment("命名猫猫")])
    assert issue(ob, evt)
    assert sent == ["已收 -> 猫猫"]

    sent.clear()
    assert issue(ob, group_event("猫猫.jpg", message_id=2))
    assert sent == [onebot.to_cq_image(png(1))]

    # 同图同名重复存
    sent.clear()
    evt = group_event(segments=[image_segment("https://img.test/1.png"), text_segment("命名 猫猫")], message_id=3)
    assert issue(ob, evt)
    assert sent == ["这张已经收过了 -> 猫猫"]
    assert len(ob.react.store.saved_images("猫猫")) == 1

    # 同名多图 + *N 不足补「没了」，且不重复
    evt = group_event(segments=[image_segment("https://img.test/2.png"), text_segment("命名猫猫")], message_id=4)
    assert issue(ob, evt)
    sent.clear()
    assert issue(ob, group_event("猫猫.jpg*5", message_id=5))
    assert sent[-1] == "没了"
    assert sorted(sent[:-1]) == sorted([onebot.to_cq_image(png(1)), onebot.to_cq_image(png(2))])


def test_fetch_unknown_and_invalid_and_no_image(tmp_path, monkeypatch):
    ob, sent = make_client(tmp_path, monkeypatch)
    assert issue(ob, group_event("不存在.jpg"))
    assert sent == ["换个关键词逝世吧……"]
    sent.clear()
    assert issue(ob, group_event("命名a.jpg", message_id=2))
    assert "关键词" in sent[0]
    sent.clear()
    assert issue(ob, group_event("命名孤单", message_id=3))
    assert sent == ["没找到要命名的图，先发图或引用图片再命名~"]


def test_save_by_reply_and_recent_image(tmp_path, monkeypatch):
    ob, sent = make_client(tmp_path, monkeypatch)

    async def send_action(action, params, timeout_s=15.0):
        assert action == "get_msg"
        return {"status": "ok", "data": {
            "sender": {"user_id": 20002},
            "message": [image_segment("https://img.test/3.png")],
            "raw_message": "[CQ:image,url=https://img.test/3.png]",
        }}

    monkeypatch.setattr(ob, "send_action", send_action)
    evt = group_event(segments=[{"type": "reply", "data": {"id": "555"}}, text_segment("命名狗子")])
    assert issue(ob, evt)
    assert sent == ["已收 -> 狗子"]
    row = ob.react.store.saved_images("狗子")[0]
    assert row["room"] == "qq_group_90001" and row["source_message_id"] == "555"

    # 先发图后命名（分发式）：图片本身不触发，紧接着命名取最近一张
    sent.clear()
    img_evt = group_event(segments=[image_segment("https://img.test/4.png")], sender=20002, message_id=6)
    assert not issue(ob, img_evt)
    assert issue(ob, group_event("命名兔子", sender=20002, message_id=7))
    assert sent == ["已收 -> 兔子"]

    # 超过 2 分钟的最近图不算
    sent.clear()
    key = ("qq_group_90001", "20002")
    ts, urls, mid = ob._recent_images[key]
    ob._recent_images[key] = (time.time() - 121, urls, mid)
    assert issue(ob, group_event("命名过期", sender=20002, message_id=8))
    assert sent == ["没找到要命名的图，先发图或引用图片再命名~"]


def test_private_and_whitelist_and_fetch_cap(tmp_path, monkeypatch):
    ob, sent = make_client(tmp_path, monkeypatch)
    # 非 active 群不触发
    assert not issue(ob, group_event("猫猫.jpg", group=90002))
    assert sent == []

    # 私聊存图+取图（图库全局共享）
    priv = {"post_type": "message", "message_type": "private", "user_id": 20001,
            "raw_message": "", "message_id": 1,
            "message": [image_segment("https://img.test/5.png"), text_segment("命名私图")]}
    assert issue(ob, priv)
    assert sent == ["已收 -> 私图"]
    sent.clear()
    assert issue(ob, group_event("私图.jpg", message_id=2))
    assert sent == [onebot.to_cq_image(png(5))]

    # *N 超过上限按 10 发并提示
    from fmbot.media_bridge import archive_image
    store = ob.react.store
    for i in range(6, 16):
        ref = archive_image(ob.cfg, png(i))
        assert store.add_saved_image("多图", ref, ref.removeprefix("media:fm_archive_"),
                                     "qq_group_90001", "20001", "9")
    sent.clear()
    assert issue(ob, group_event("多图.jpg*99", message_id=3))
    assert len(sent) == 11 and sent[-1] == "一次最多发 10 张哦"
    payloads = {base64.b64decode(c.split("base64://")[1].rstrip("]")) for c in sent[:-1]}
    assert len(payloads) == 10


def test_save_by_reply_archived_hit_no_network(tmp_path, monkeypatch):
    """引用刚发过的图：归档已落盘时直接命中，不 get_msg、不下载、<2s。"""
    ob, sent = make_client(tmp_path, monkeypatch)
    from fmbot.media_bridge import archive_image
    ref = archive_image(ob.cfg, png(7))
    assert ref
    ob._archived_by_message["555"] = [ref]

    async def send_action(action, params, timeout_s=15.0):
        raise AssertionError("archived hit must not call OneBot")

    def no_download(url, timeout_s=6.0):
        raise AssertionError("archived hit must not download")

    monkeypatch.setattr(ob, "send_action", send_action)
    monkeypatch.setattr(onebot, "_download_image_bytes", no_download)
    evt = group_event(segments=[{"type": "reply", "data": {"id": "555"}}, text_segment("命名 橘猫")])
    started = time.monotonic()
    assert issue(ob, evt)
    assert time.monotonic() - started < 2.0
    assert sent == ["已收 -> 橘猫"]


def test_save_by_reply_dead_url_falls_back_to_archive(tmp_path, monkeypatch):
    """引用旧图且 URL 已失效：按引用发送者+时间命中归档副本。"""
    ob, sent = make_client(tmp_path, monkeypatch)
    from fmbot.media_bridge import archive_image
    ref = archive_image(ob.cfg, png(8))
    assert ref
    ts = time.time() - 3600
    ob.react.store.add_room_log("qq_group_90001", "20002", "someone", "[图片]",
                                created_at=ts, image_urls=[ref])

    async def send_action(action, params, timeout_s=15.0):
        assert action == "get_msg" and timeout_s <= 3.0
        return {"status": "ok", "data": {
            "sender": {"user_id": 20002}, "time": int(ts),
            "message": [image_segment("https://img.test/dead.png")],
            "raw_message": "[CQ:image,url=https://img.test/dead.png]",
        }}

    monkeypatch.setattr(ob, "send_action", send_action)
    evt = group_event(segments=[{"type": "reply", "data": {"id": "556"}}, text_segment("命名 旧猫")])
    started = time.monotonic()
    assert issue(ob, evt)
    assert time.monotonic() - started < 2.0
    assert sent == ["已收 -> 旧猫"]
    assert ob.react.store.saved_images("旧猫")[0]["media_ref"] == ref


def test_saved_image_switch_parse():
    assert saved_image_switch_command("开启存图") is True
    assert saved_image_switch_command("存图开") is True
    assert saved_image_switch_command(" 打开 存图 ") is True
    assert saved_image_switch_command("关闭存图") is False
    assert saved_image_switch_command("存图关") is False
    assert saved_image_switch_command("存图状态") == "status"
    # 非全文精确匹配不误触发
    assert saved_image_switch_command("关闭存图吧") is None
    assert saved_image_switch_command("我想关闭存图") is None
    assert saved_image_switch_command("存图") is None


def test_saved_image_switch_per_group(tmp_path, monkeypatch):
    ob, sent = make_client(tmp_path, monkeypatch)
    ob.cfg.active_groups.append("90002")
    member = 20002  # 非主人群友也可控制

    # 默认开启 + 状态查询
    assert issue(ob, group_event("存图状态", sender=member, message_id=1))
    assert sent == ["本群存图当前已开启。"]
    sent.clear()
    evt = group_event(segments=[image_segment("https://img.test/1.png"), text_segment("命名猫猫")],
                      sender=member, message_id=2)
    assert issue(ob, evt)
    assert sent == ["已收 -> 猫猫"]

    # 群友关闭 + 重复关闭有回复
    sent.clear()
    assert issue(ob, group_event("关闭存图", sender=member, message_id=3))
    assert sent == ["存图已关闭。"]
    sent.clear()
    assert issue(ob, group_event("关闭存图", sender=member, message_id=4))
    assert sent == ["本群存图已经是关闭状态。"]
    sent.clear()
    assert issue(ob, group_event("存图状态", sender=member, message_id=5))
    assert sent == ["本群存图当前已关闭。"]

    # 关闭后命名与取图完全无响应（让给彼方，不进模型）
    sent.clear()
    evt = group_event(segments=[image_segment("https://img.test/2.png"), text_segment("命名狗狗")],
                      sender=member, message_id=6)
    assert not issue(ob, evt)
    assert sent == [] and ob.react.store.saved_images("狗狗") == []
    assert not issue(ob, group_event("猫猫.jpg", sender=member, message_id=7))
    assert sent == []

    # 两群互不影响；私聊不受群开关影响
    assert issue(ob, group_event("猫猫.jpg", sender=member, group=90002, message_id=8))
    assert sent == [onebot.to_cq_image(png(1))]
    sent.clear()
    priv = {"post_type": "message", "message_type": "private", "user_id": 20001,
            "raw_message": "猫猫.jpg", "message_id": 9}
    assert issue(ob, priv)
    assert sent == [onebot.to_cq_image(png(1))]

    # 持久化：新开 store（模拟重启）状态保留
    reopened = StateStore(tmp_path / "state.db")
    assert saved_image_enabled(reopened, "qq_group_90001") is False
    assert saved_image_enabled(reopened, "qq_group_90002") is True

    # 重新开启恢复 + 重复开启有回复
    sent.clear()
    assert issue(ob, group_event("开启存图", sender=member, message_id=10))
    assert sent == ["存图已开启。"]
    sent.clear()
    assert issue(ob, group_event("开启存图", sender=member, message_id=11))
    assert sent == ["本群存图已经是开启状态。"]
    sent.clear()
    assert issue(ob, group_event("猫猫.jpg", sender=member, message_id=12))
    assert sent == [onebot.to_cq_image(png(1))]
