"""New-group join: invite auto-approve (owner), stranger pending, registration."""
import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fmbot.admin_queries import AdminQueryService
from fmbot.config import BotConfig
from fmbot.onebot import OneBotClient
from fmbot.store import StateStore


def _driver(tmp_path, monkeypatch):
    cfg = BotConfig(bot_qq="3471095459", owner_ids=["2822751355"],
                    active_groups=["819641961"], active_users=["2822751355"])
    store = StateStore(str(tmp_path / "t.db"))
    react = SimpleNamespace(store=store)
    drv = OneBotClient.__new__(OneBotClient)
    drv.cfg = cfg
    drv.react = react
    drv._ws = None
    drv._loop = None
    drv._pending = {}
    actions = []

    def fake_send(action, params, timeout_s=15.0):
        actions.append((action, params))
        if action == "get_group_info":
            return {"status": "ok", "data": {"group_name": "百鹤岛"}}
        return {"status": "ok", "data": {}}

    drv.send_action_sync = fake_send
    notes = []
    drv.notify_owner = notes.append
    persisted = {}
    monkeypatch.setattr("fmbot.onebot.save_runtime_overrides",
                        lambda updates: persisted.update(updates))
    return drv, store, actions, notes, persisted


def test_owner_invite_auto_approved_and_registered(tmp_path, monkeypatch):
    drv, store, actions, notes, persisted = _driver(tmp_path, monkeypatch)
    evt = {"post_type": "request", "request_type": "group", "sub_type": "invite",
           "group_id": 835527851, "user_id": 2822751355, "flag": "flag-1"}
    assert drv.is_claimed_event(evt)
    drv._handle_group_request(evt)
    assert ("set_group_add_request",
            {"flag": "flag-1", "sub_type": "invite", "approve": True}) in actions
    assert "835527851" in drv.cfg.active_groups
    assert "835527851" in persisted["active_groups"]
    rec = json.loads(store.get_kv("group_registry:835527851"))
    assert rec["active"] is True and rec["name"] == "百鹤岛"
    # backend list shows the group before any message
    counts = AdminQueryService(store).groups_counts()
    assert "835527851" in counts["chat_groups"]
    assert counts["group_names"]["835527851"] == "百鹤岛"
    # new group message is claimed (can speak when addressed)
    msg = {"post_type": "message", "message_type": "group", "group_id": 835527851,
           "user_id": 2822751355}
    assert drv.is_claimed_event(msg)


def test_stranger_invite_pending_not_approved(tmp_path, monkeypatch):
    drv, store, actions, notes, persisted = _driver(tmp_path, monkeypatch)
    evt = {"post_type": "request", "request_type": "group", "sub_type": "invite",
           "group_id": 999000111, "user_id": 123456, "flag": "flag-2"}
    drv._handle_group_request(evt)
    assert not any(a == "set_group_add_request" for a, _ in actions)
    assert "999000111" not in drv.cfg.active_groups
    pending = json.loads(store.get_kv("pending_group_invite:999000111"))
    assert pending["inviter"] == "123456"
    assert notes  # owner notified


def test_group_increase_self_by_owner_registers_active(tmp_path, monkeypatch):
    drv, store, actions, notes, persisted = _driver(tmp_path, monkeypatch)
    evt = {"post_type": "notice", "notice_type": "group_increase", "sub_type": "invite",
           "group_id": 835527851, "user_id": 3471095459, "operator_id": 2822751355}
    assert drv.is_claimed_event(evt)
    drv._handle_group_increase(evt)
    assert "835527851" in drv.cfg.active_groups
    rec = json.loads(store.get_kv("group_registry:835527851"))
    assert rec["active"] is True


def test_group_increase_self_by_stranger_visible_not_active(tmp_path, monkeypatch):
    drv, store, actions, notes, persisted = _driver(tmp_path, monkeypatch)
    evt = {"post_type": "notice", "notice_type": "group_increase", "sub_type": "invite",
           "group_id": 999000222, "user_id": 3471095459, "operator_id": 123456}
    drv._handle_group_increase(evt)
    assert "999000222" not in drv.cfg.active_groups
    counts = AdminQueryService(store).groups_counts()
    assert "999000222" in counts["chat_groups"]  # backend-visible, switchable
