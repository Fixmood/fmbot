import json, time
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from fmbot.store import StateStore
from fmbot import admin_awareness as aa

def _setup(tmp_path):
    store = StateStore(tmp_path / "t.db")
    store.add_room_log("qq_group_111", "1001", "群友甲", "hello")
    store.create_approval("code_action", "重启服务 token=abc123secret", {})
    store.add_social_event("friend_request", user_id="2002", user_name="新人")
    store.add_goal("盯梢测试", "巡检")
    store.admin_schedule_create("qq_group_111", "早安", time.time() + 3600)
    store.record_tool_call("web_search", False, 100, "timeout password=hunter2")
    store.set_tool_enabled("ai_draw", False)
    state = {
        "audit": [{"action": "update", "collection": "skills", "item_id": "ai_draw",
                   "actor": "admin", "at": time.time()}],
        "recent_errors": [{"component": "slow", "error": "慢接口 token=xyzsecret",
                           "actor": "admin", "at": time.time(), "path": "/api/x"}],
        "pinned_chats": ["111"], "muted_chats": [], "unmuted_chats": ["222"],
        "hidden_chats": ["333"],
    }
    sp = tmp_path / "state.json"; sp.write_text(json.dumps(state))
    aa._file_cache.clear()
    return store, sp

def test_owner_private_full(tmp_path):
    store, sp = _setup(tmp_path)
    snap = aa.snapshot(store, is_owner=True, private=True, chat_id="111", state_path=sp)
    assert snap["scope"] == "owner"
    assert snap["pending_approvals"] == 1 and snap["pending_social"] == 1
    assert snap["today_tool_fails"] == 1
    assert snap["disabled_skills"] == ["ai_draw"]
    assert snap["ui_state"]["current_chat_pinned"] is True
    assert snap["ui_state"]["current_chat_muted"] is True  # default muted, not in exceptions
    assert snap["recent_audit"][0]["collection"] == "skills"
    blob = json.dumps(snap, ensure_ascii=False)
    assert "xyzsecret" not in blob and "hunter2" not in blob and "abc123secret" not in blob

def test_group_and_nonowner_safe(tmp_path):
    store, sp = _setup(tmp_path)
    for owner, private in [(True, False), (False, True), (False, False)]:
        snap = aa.snapshot(store, is_owner=owner, private=private, chat_id="111", state_path=sp)
        assert snap["scope"] == "safe"
        for k in ("recent_audit", "ui_state", "pending_approvals", "latest_backend_error"):
            assert k not in snap

def test_context_block_compact(tmp_path):
    store, sp = _setup(tmp_path)
    aa.ADMIN_STATE_PATH = sp
    aa._file_cache.clear()
    owner_blk = aa.context_block(store, is_owner=True, private=True, chat_id="111", model_name="gpt-test")
    assert "待审2" in owner_blk and "gpt-test" in owner_blk and len(owner_blk) < 600
    group_blk = aa.context_block(store, is_owner=True, private=False, chat_id="111")
    assert "待审" not in group_blk and "gpt-test" not in group_blk and len(group_blk) < 300

def test_admin_sent_marked(tmp_path):
    store, sp = _setup(tmp_path)
    sent = [{"chat_id": "111", "body_text": "老大直发的一句", "recorded_at": time.time()}]
    sentp = tmp_path / "sent.json"; sentp.write_text(json.dumps(sent))
    aa.ADMIN_STATE_PATH = sp; aa.ADMIN_SENT_PATH = sentp
    aa._file_cache.clear()
    blk = aa.context_block(store, is_owner=False, private=False, chat_id="111")
    assert "老大曾从后台以你的身份直发" in blk and "老大直发的一句" in blk
