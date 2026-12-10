from pathlib import Path

import pytest

from fmbot.config import BotConfig, CredentialVault
from fmbot.legacy_chat import legacy_chat_keys
from fmbot.persona import build_persona_context
from fmbot.react import ReactEngine, select_tool_schemas
from fmbot.skill_forge import SkillForge
from fmbot.store import StateStore
from fmbot.tools import ToolRegistry


@pytest.fixture
def memory(tmp_path):
    root = tmp_path / "memory"
    cfg = BotConfig(memory_dir=str(root), active_users=["101"])
    vault = CredentialVault()
    store = StateStore(tmp_path / "state.db")
    tools = ToolRegistry(cfg, vault, store, SkillForge(tmp_path / "skills", tmp_path / "ws"))
    return root, cfg, tools, ReactEngine(cfg, vault, store, None, tools)


def seed(root: Path, path: str, text: str) -> None:
    fp = root / path
    fp.parent.mkdir(parents=True, exist_ok=True)
    fp.write_text(text, encoding="utf-8")


def test_memory_search_is_available_to_members_and_bound_to_context(memory):
    root, _, tools, _ = memory
    ctx = {"chat_id": "9001", "chat_kind": "group", "sender_id": "101"}
    seed(root, "qq/chat/9001.md", "计划周五发布")
    seed(root, "qq/chat/9002.md", "计划-其他群")
    seed(root, "qq/chat/private/9001.md", "计划-同号私聊")
    seed(root, "qq/sender/101.md", "计划-本人笔记")
    seed(root, "qq/sender/102.md", "计划-其他成员")
    seed(root, "self/notes/secret.md", "计划-内部笔记")
    args = {"query": "计划", "chat_id": "9002", "target_user_id": "102"}

    def names(schemas):
        return {schema["function"]["name"] for schema in schemas}

    assert "memory_search" in names(tools.openai_schemas(is_owner=False))
    assert "memory_search" in names(select_tool_schemas("查记忆", tools.openai_schemas(is_owner=True)))
    result = tools.execute("memory_search", args, ctx)
    assert result["ok"]
    assert {hit["snippet"] for hit in result["hits"]} == {"计划周五发布", "计划-本人笔记"}
    assert tools.execute("memory_search", args, {"is_owner": True})["hits"] == []


def test_chat_memory_permissions_clear_and_auto_retrieval(memory):
    root, _, tools, engine = memory
    group = {"chat_id": "9001", "chat_kind": "group", "sender_id": "101"}
    owner = {**group, "is_owner": True}
    seed(root, "qq/chat/9001.md", "燕麦饼干的配方；第一行")
    seed(root, "qq/chat/9002.md", "燕麦饼干跨群机密")
    seed(root, "qq/chat/101.md", "类型不明的旧共享记录")
    assert tools.execute("chat_memory", {"action": "read"}, group)["content"].startswith("燕麦饼干")
    assert not tools.execute("chat_memory", {"action": "replace", "content": "越权覆盖"}, group)["ok"]
    assert not tools.execute("chat_memory", {"action": "clear"}, group)["ok"]
    assert tools.execute("chat_memory", {"action": "read"}, {**group, "chat_id": "101"})["content"] == ""

    prompt = engine._build_system_prompt(False, "group", "9001", "101", "燕麦饼干怎么做", False)
    assert "燕麦饼干的配方" in prompt
    assert "燕麦饼干跨群机密" not in prompt
    assert "燕麦饼干的配方" not in engine._build_system_prompt(False, "group", "9001", "101", "早上好", False)
    assert tools.execute("chat_memory", {"action": "replace", "content": "新配方"}, owner)["ok"]
    assert tools.execute("chat_memory", {"action": "read"}, group)["content"] == "新配方"
    assert tools.execute("chat_memory", {"action": "clear"}, owner)["ok"]
    assert tools.execute("chat_memory", {"action": "read"}, group)["content"] == ""
    assert (root / "qq/chat/9001.md").exists()


def test_persona_overrides_and_members_group_style(memory):
    _, cfg, tools, _ = memory
    owner = {"is_owner": True, "chat_kind": "group", "chat_id": "9001", "sender_id": "101"}
    guest = {**owner, "is_owner": False, "sender_id": "102"}

    def change(tool, content, ctx, **options):
        return tools.execute(tool, {"action": "replace", "content": content, **options}, ctx)

    assert change("chat_persona", "群默认提示", owner, default=True)["ok"]
    assert change("chat_persona", "当前群提示", owner)["ok"]
    assert change("chat_persona", "指定私聊提示", owner, target_chat_id="9001", chat_kind="private")["ok"]
    assert not change("chat_persona", "越权人设", guest)["ok"]
    assert change("member_style", "专属简短措辞", guest)["ok"]
    assert not change("member_style", "冒充改风格", guest, target_user_id="101")["ok"]
    assert change("member_style", "主人代设的风格", owner, target_user_id="103")["ok"]

    def persona(kind, chat, sender):
        return build_persona_context(cfg, kind, chat, sender, "", False)

    assert "当前群提示" in persona("group", "9001", "102")
    assert "专属简短措辞" in persona("group", "9002", "102")
    assert "专属简短措辞" not in persona("group", "9002", "103")
    assert "主人代设的风格" in persona("group", "9002", "103")
    assert "指定私聊提示" in persona("private", "9001", "102")
    assert "专属简短措辞" not in persona("private", "9001", "102")
    assert tools.execute("chat_persona", {"action": "clear"}, owner)["ok"]
    assert "当前群提示" not in persona("group", "9001", "102")
    assert "群默认提示" in persona("group", "9001", "102")


def test_matrix_memory_keeps_room_and_verified_bridge_identity_separate(memory):
    root, cfg, tools, _ = memory
    room = "!same:a.test"
    _, (legacy_id, _) = legacy_chat_keys(f"mx_room_{room}")
    seed(root, f"matrix/chat/{legacy_id}.md", "旧版房间记录")
    seed(root, "qq/sender/101.md", "QQ 个人资料")
    owner = {"source": "matrix", "chat_kind": "group", "chat_id": room,
             "sender_id": "@qq_101:foreign.test", "is_owner": True}
    assert tools.execute("chat_memory", {"action": "read"}, owner)["content"] == "旧版房间记录"
    assert tools.execute("chat_memory", {"action": "read"}, {**owner, "chat_id": "!same:a_test"})["content"] == ""
    assert tools.execute("memory_search", {"query": "个人资料"}, owner)["hits"] == []
    bridged = {**owner, "sender_id": "@qq_101:pfeiwu.com"}
    assert tools.execute("memory_search", {"query": "个人资料"}, bridged)["hits"][0]["scope"] == "sender"
    assert tools.execute("chat_persona", {"action": "replace", "content": "Matrix 专用人设"}, owner)["ok"]
    assert "Matrix 专用人设" in build_persona_context(cfg, "group", room, owner["sender_id"], "", False, "matrix")
    assert "Matrix 专用人设" not in build_persona_context(cfg, "group", "!same:a_test", owner["sender_id"], "", False, "matrix")


def test_memory_rejects_symlinks_and_invalid_ids(memory):
    root, _, tools, _ = memory
    seed(root, "self/secret.md", "hidden")
    directory = root / "qq/chat/group"
    directory.mkdir(parents=True)
    (directory / "9001.md").symlink_to(root / "self/secret.md")
    ctx = {"chat_kind": "group", "chat_id": "9001", "sender_id": "101", "is_owner": True}
    assert tools.execute("chat_memory", {"action": "read"}, ctx)["content"] == ""
    assert not tools.execute("chat_memory", {"action": "replace", "content": "change"}, ctx)["ok"]
    assert not tools.execute("chat_memory", {"action": "read"}, {**ctx, "chat_id": "../../self/secret"})["ok"]
    assert (root / "self/secret.md").read_text(encoding="utf-8") == "hidden"


def test_bridged_group_memory_is_shared_and_other_rooms_are_isolated(memory):
    root, cfg, tools, _ = memory
    room = "!bridge:pfeiwu.com"
    cfg.matrix_qq_bridges[room] = "9001"
    qq = {"source": "qq", "chat_kind": "group", "chat_id": "9001", "sender_id": "101"}
    mx = {"source": "matrix", "chat_kind": "group", "chat_id": room, "sender_id": "@qq_101:pfeiwu.com"}
    seed(root, "qq/chat/group/9001.md", "计划甲")
    seed(root, "matrix/chat/%21bridge%3Apfeiwu.com.md", "计划乙")
    seed(root, "qq/sender/101.md", "计划丙")
    query = {"query": "计划"}
    for ctx in (qq, mx):
        hits = tools.execute("memory_search", query, ctx)["hits"]
        assert {hit["snippet"] for hit in hits} == {"计划甲", "计划乙", "计划丙"}
    other = {**mx, "chat_id": "!other:pfeiwu.com", "sender_id": "@guest:pfeiwu.com"}
    assert tools.execute("memory_search", query, other)["hits"] == []
    assert tools.execute("chat_memory", {"action": "replace", "content": "计划丁"},
                         {**mx, "is_owner": True})["ok"]
    assert tools.execute("chat_memory", {"action": "read"}, qq)["content"] == "计划丁"
    assert tools.execute("chat_memory", {"action": "clear"}, {**qq, "is_owner": True})["ok"]
    assert tools.execute("chat_memory", {"action": "read"}, mx)["content"] == ""
