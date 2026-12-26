"""Conversation-scoped memory and compatibility with the legacy Markdown store."""
from __future__ import annotations

import json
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


_SEARCH_STOPWORDS = {
    "这个", "那个", "什么", "怎么", "可以", "没有", "一下", "知道", "觉得",
    "是不是", "有没有", "我们", "你们", "自己", "现在", "为什么", "为啥",
    "还是", "已经", "就是", "不是", "一个", "一些", "出来", "起来", "东西",
    "的话", "因为", "所以", "但是", "然后", "或者", "如果",
}

_PROFILES_CACHE: dict[str, tuple[float, dict]] = {}
_SLANG_CACHE: dict[str, tuple[float, list[tuple[list[str], str, set[str]]]]] = {}


def _extract_cjk_terms(text: str) -> set[str]:
    low = (text or "").casefold()
    base = set(re.findall(r"[a-z0-9_]{2,}|[\u3400-\u9fff]+", low))
    terms: set[str] = set()
    for word in base:
        if word not in _SEARCH_STOPWORDS:
            terms.add(word)
        if re.fullmatch(r"[\u3400-\u9fff]{3,}", word):
            for n in (2, 3):
                for i in range(len(word) - n + 1):
                    g = word[i:i + n]
                    if g not in _SEARCH_STOPWORDS:
                        terms.add(g)
    return terms


def _normalize_qq_sender_id(sender_id: str) -> str:
    sid = str(sender_id or "").strip()
    m = re.match(r"^@qq_([0-9]{1,32}):", sid)
    if m:
        return m.group(1)
    return sid if _qq_id(sid) else ""


def lookup_sender_profile(root: Path | str, sender_id: str, sender_name: str = "", limit: int = 280) -> str:
    """Read distilled sender profile with mtime caching; returns empty string when absent."""
    try:
        fp = _safe_path(root, Path("qq", "sender_profiles.json"))
    except (OSError, ValueError):
        return ""
    try:
        st = fp.stat()
    except OSError:
        return ""
    key = str(fp)
    cached = _PROFILES_CACHE.get(key)
    if cached and cached[0] == st.st_mtime:
        data = cached[1]
    else:
        try:
            loaded = json.loads(fp.read_text(encoding="utf-8", errors="ignore"))
            data = loaded if isinstance(loaded, dict) else {}
        except Exception:
            return ""
        _PROFILES_CACHE[key] = (st.st_mtime, data)

    sid = _normalize_qq_sender_id(sender_id)
    sname = (sender_name or "").strip()
    prof = None
    if sid and isinstance(data.get(sid), dict):
        prof = data[sid]
    elif sname:
        for val in data.values():
            if not isinstance(val, dict):
                continue
            pname = str(val.get("name") or "").strip()
            aliases = [str(a).strip() for a in (val.get("aliases") or []) if str(a).strip()]
            if pname == sname or sname in aliases:
                prof = val
                break
    if not isinstance(prof, dict):
        return ""
    summary = str(prof.get("summary") or "").strip()
    if not summary:
        return ""
    label = str(prof.get("name") or sname or sid).strip()
    line = f"{label}：{summary}" if label and label not in summary[:len(label) + 4] else summary
    return line[:limit]


def _load_slang_entries(root: Path | str) -> list[tuple[list[str], str, set[str]]]:
    try:
        fp = _safe_path(root, Path("self", "cross_group_slang.md"))
    except (OSError, ValueError):
        return []
    try:
        st = fp.stat()
    except OSError:
        return []
    key = str(fp)
    cached = _SLANG_CACHE.get(key)
    if cached and cached[0] == st.st_mtime:
        return cached[1]
    entries: list[tuple[list[str], str, set[str]]] = []
    try:
        raw_lines = fp.read_text(encoding="utf-8", errors="ignore").splitlines()
    except OSError:
        return []
    for ln in raw_lines:
        s = ln.strip()
        if not s.startswith("- ") or len(s) < 8:
            continue
        body = s[2:].strip()
        head = ""
        m_bold = re.match(r"\*\*([^*]{1,80})\*\*", body)
        if m_bold:
            head = m_bold.group(1)
        elif "：" in body:
            head = body.split("：", 1)[0]
        elif ":" in body:
            head = body.split(":", 1)[0]
        head_tokens = [
            tok.strip().casefold()
            for tok in re.split(r"[/、，,()（）\s]+", head)
            if len(tok.strip()) >= 2 and tok.strip().casefold() not in _SEARCH_STOPWORDS
        ]
        # Include any aliases noted in "曾用名：..." or "主昵称：..." inside the first parenthetical
        m_alias = re.search(r"（([^）]{1,80})）", body[:140])
        if m_alias:
            al_txt = m_alias.group(1)
            for m_seg in re.finditer(r"(?:曾用名|主昵称|外号|别名)[：:]\s*([^，,；;）]+)", al_txt):
                for tok in re.split(r"[/、，,\s]+", m_seg.group(1)):
                    t = tok.strip().casefold()
                    if len(t) >= 2 and t not in _SEARCH_STOPWORDS and t not in head_tokens:
                        head_tokens.append(t)
        toks = _extract_cjk_terms(body)
        entries.append((head_tokens, s[:220], toks))
    _SLANG_CACHE[key] = (st.st_mtime, entries)
    return entries


def search_cross_group_slang(root: Path | str, query: str, recent_context: str = "", max_items: int = 3) -> list[str]:
    """Match relevant cross-group slang/nickname entries against query + recent chat tail."""
    combined = ((query or "").strip() + "\n" + (recent_context or "")[-250:]).strip()
    if len(combined) < 2:
        return []
    entries = _load_slang_entries(root)
    if not entries:
        return []
    q_low = (query or "").casefold()
    c_low = combined.casefold()
    q_terms = _extract_cjk_terms(combined)
    scored: list[tuple[int, str]] = []
    for head_tokens, line, body_terms in entries:
        score = 0
        for ht in head_tokens:
            if ht in q_low:
                score += 10
            elif ht in c_low:
                score += 6
        if score == 0:
            overlap = q_terms & body_terms
            # Require stronger overlap when only matching body description text
            if len(overlap) >= 3:
                score += len(overlap)
        else:
            score += min(4, len(q_terms & body_terms))
        if score > 0:
            scored.append((score, line))
    scored.sort(key=lambda item: -item[0])
    seen: set[str] = set()
    out: list[str] = []
    for _, line in scored:
        if line not in seen:
            seen.add(line)
            out.append(line)
            if len(out) >= max_items:
                break
    return out


def search_memory(root: Path | str, ctx: dict, query: str) -> list[dict]:
    # Only current conversation and current sender are eligible, including for the owner.
    terms = _extract_cjk_terms(query)
    hits = []
    for kind in ("chat", "sender"):
        paths = scope_paths(ctx, kind)
        combine = bool(paths and paths[0].parts[0] == "shared")
        for line in read_memory(root, paths, combine=combine).splitlines():
            score = sum(term in line.casefold() for term in terms)
            if score and line.strip():
                hits.append({"scope": kind, "score": score, "snippet": line.strip()[:420]})
    return sorted(hits, key=lambda hit: -hit["score"])[:5]
