"""Conversation-scoped memory and compatibility with the legacy Markdown store."""
from __future__ import annotations

import re
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import quote

from .legacy_chat import legacy_chat_keys


def legacy_bridge_qq_id(sender: str) -> str:
    """Recognize only identities in the legacy bridge's Matrix namespace."""
    matched = re.fullmatch(r"@qq_([0-9]+):pfeiwu\.com", sender)
    return matched[1] if matched else ""


def _qq_id(value: str) -> bool:
    return bool(re.fullmatch(r"[0-9]{1,32}", value))


def scope_paths(ctx: dict, kind: str) -> list[Path]:
    chat = str(ctx.get("chat_id") or "")
    sender = str(ctx.get("sender_id") or "")
    matrix = str(ctx.get("source") or "").lower() in ("matrix", "mx") or chat.startswith("!")
    chat_kind = ctx.get("chat_kind")
    if kind in ("sender", "member_style"):
        if kind == "member_style" and chat_kind != "group":
            return []
        qq_id = legacy_bridge_qq_id(sender) if matrix else sender
        if _qq_id(qq_id):
            return [Path("qq", kind, f"{qq_id}.md")]
        if matrix and re.fullmatch(r"@[^:/\s]+:[^/\s]+", sender):
            paths = [Path("matrix", kind, quote(sender, safe="") + ".md")]
            if kind == "sender":
                paths.append(Path("matrix", kind, f"{sender}.md"))
            return paths
        return []
    if kind == "chat" and chat_kind == "group":
        bridges = ctx.get("memory_bridges", {})
        group = bridges.get(chat, "") if matrix else chat
        if _qq_id(group):
            rooms = [room for room, qq in bridges.items() if qq == group]
            if rooms:
                qq_ctx = {**ctx, "source": "qq", "chat_id": group, "memory_bridges": {},
                          "legacy_chat_ambiguous": group in ctx.get("memory_active_users", ())}
                paths = [Path("shared", "chat", f"{group}.md"), *scope_paths(qq_ctx, kind)]
                for room in rooms:
                    room_ctx = {**ctx, "source": "matrix", "chat_id": room, "memory_bridges": {}}
                    paths.extend(scope_paths(room_ctx, kind))
                return list(dict.fromkeys(paths))
    if matrix:
        if not re.fullmatch(r"![^:/\s]+:[^/\s]+", chat):
            return []
        filename = quote(chat, safe="") + ".md"
        if kind == "chat":
            _, keys = legacy_chat_keys("mx_room_" + chat)
            return [Path("matrix", "chat", filename), *[Path("matrix", "chat", f"{key}.md") for key in dict.fromkeys(keys)]]
        return [Path("matrix", "room_persona", filename)]
    if not _qq_id(chat) or chat_kind not in ("group", "private"):
        return []
    if kind == "chat":
        paths = [Path("qq", "chat", chat_kind, f"{chat}.md")]
        if chat_kind == "group" and not ctx.get("legacy_chat_ambiguous"):
            paths.append(Path("qq", "chat", f"{chat}.md"))
        return paths
    return [Path("qq", f"{chat_kind}_persona", f"{chat}.md")]


def memory_context(cfg, ctx: dict) -> dict:
    # Old QQ filenames omitted group/private type. Prefer isolation for overlapping IDs.
    return {**ctx, "legacy_chat_ambiguous": str(ctx.get("chat_id") or "") in cfg.active_users,
            "memory_active_users": cfg.active_users,
            "memory_bridges": {room: group for room, group in cfg.matrix_qq_bridges.items()
                               if room not in cfg.matrix_direct_rooms}}


def _safe_path(root: Path | str, relative: Path) -> Path:
    root = Path(root).resolve()
    if relative.is_absolute() or ".." in relative.parts:
        raise ValueError("invalid memory path")
    path = root / relative
    if path.resolve() != path:
        raise ValueError("memory path contains a symbolic link")
    return path


def read_memory(root: Path | str, paths: list[Path], limit: int = 8000, *, combine: bool = False) -> str:
    chunks = []
    for index, relative in enumerate(paths):
        try:
            with _safe_path(root, relative).open(encoding="utf-8", errors="replace") as file:
                content = file.read(limit).strip()
                if not combine or index == 0:
                    return content
                if content and content not in chunks:
                    chunks.append(content)
        except (OSError, ValueError):
            continue
    return "\n".join(chunks)[:limit]


def write_memory(root: Path | str, relative: Path, content: str) -> None:
    path = _safe_path(root, relative)
    path.parent.mkdir(parents=True, exist_ok=True)
    file = NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False)
    temporary = Path(file.name)
    try:
        with file:
            file.write(content)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def search_memory(root: Path | str, ctx: dict, query: str) -> list[dict]:
    # Only current conversation and current sender are eligible, including for the owner.
    terms = set(re.findall(r"[a-z0-9]{2,}|[\u3400-\u9fff]+", query.casefold()))
    terms |= {word[i:i + 3] for word in terms if re.fullmatch(r"[\u3400-\u9fff]{4,}", word)
              for i in range(len(word) - 2)}
    hits = []
    for kind in ("chat", "sender"):
        paths = scope_paths(ctx, kind)
        combine = bool(paths and paths[0].parts[0] == "shared")
        for line in read_memory(root, paths, combine=combine).splitlines():
            score = sum(term in line.casefold() for term in terms)
            if score and line.strip():
                hits.append({"scope": kind, "score": score, "snippet": line.strip()[:420]})
    return sorted(hits, key=lambda hit: -hit["score"])[:5]
