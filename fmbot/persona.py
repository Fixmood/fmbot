"""Humanlike switch (synced with fm-domain/admin), member styles, first-person life memory, & QQ reply formatting."""
from __future__ import annotations

import json
import re
import threading
import time
from pathlib import Path
from urllib.request import Request, urlopen

from .config import BotConfig


class HumanlikeManager:
    def __init__(self, cfg: BotConfig):
        self.cfg = cfg
        self._lock = threading.Lock()
        self._cached_at = 0.0
        self._scopes: set[str] = set()

    @staticmethod
    def scope_for(chat_kind: str, chat_id: str) -> str:
        cid = str(chat_id or "").strip()
        if not cid:
            return ""
        if cid.startswith("!") and ":" in cid:
            return f"matrix:room:{cid}"
        kind = "group" if chat_kind == "group" else "private"
        return f"qq:{kind}:{cid}"

    def _refresh_locked(self, force: bool = False) -> set[str]:
        now = time.time()
        if not force and (now - self._cached_at) < max(2.0, float(self.cfg.humanlike_cache_ttl or 15.0)):
            return set(self._scopes)
        loaded: set[str] = set()
        ok = False
        try:
            url = self.cfg.domain_url.rstrip("/") + "/humanlike"
            with urlopen(Request(url, method="GET"), timeout=2.5) as resp:
                obj = json.loads(resp.read().decode("utf-8", errors="ignore"))
            if isinstance(obj, dict) and isinstance(obj.get("scopes"), list):
                loaded = {str(x).strip() for x in obj["scopes"] if str(x).strip()}
                ok = True
        except Exception:
            pass
        if not ok:
            sf = Path(self.cfg.humanlike_dir) / "scopes.txt"
            if sf.is_file():
                try:
                    loaded = {ln.strip() for ln in sf.read_text(encoding="utf-8", errors="ignore").splitlines() if ln.strip()}
                    ok = True
                except Exception:
                    pass
        if ok:
            self._scopes = loaded
            self._cached_at = now
        return set(self._scopes)

    def all_scopes(self, force: bool = False) -> list[str]:
        with self._lock:
            return sorted(self._refresh_locked(force=force))

    def is_enabled(self, chat_kind: str, chat_id: str) -> bool:
        sc = self.scope_for(chat_kind, chat_id)
        if not sc:
            return False
        with self._lock:
            return sc in self._refresh_locked(force=False)

    def set_enabled(self, chat_kind: str, chat_id: str, enabled: bool, scope_override: str = "") -> dict:
        sc = scope_override.strip() or self.scope_for(chat_kind, chat_id)
        if not sc:
            return {"ok": False, "error": "missing scope/chat_id"}
        url = self.cfg.domain_url.rstrip("/") + "/humanlike"
        payload = json.dumps({"scope": sc, "enabled": bool(enabled)}, ensure_ascii=False).encode("utf-8")
        try:
            req = Request(url, data=payload, headers={"Content-Type": "application/json"}, method="POST")
            with urlopen(req, timeout=4.0) as resp:
                res = json.loads(resp.read().decode("utf-8", errors="ignore"))
        except Exception as exc:
            return {"ok": False, "error": f"fm-domain humanlike sync failed: {exc}"}
        with self._lock:
            if enabled:
                self._scopes.add(sc)
            else:
                self._scopes.discard(sc)
            self._cached_at = time.time()
        return {"ok": True, "scope": sc, "enabled": bool(enabled), "remote": res}


def _read_md_safe(path: Path, max_chars: int = 1200) -> str:
    try:
        if path.is_file():
            return path.read_text(encoding="utf-8", errors="ignore").strip()[:max_chars]
    except Exception:
        pass
    return ""


def _read_life_context(user_text: str) -> str:
    parts: list[str] = []
    # 1. World state & Beijing daily routine
    try:
        st_p = Path("/opt/fm-world-bridge/state.json")
        if st_p.is_file():
            st = json.loads(st_p.read_text(encoding="utf-8", errors="ignore"))
            city = str(st.get("city") or "")
            road = str(st.get("road") or st.get("place") or "")
            phase = str(st.get("life_phase") or "")
            meal = st.get("meal_info") if isinstance(st.get("meal_info"), dict) else {}
            food = str(meal.get("food_name") or "")
            phase_cn = {"sleep": "深夜在房间休息准备睡觉", "breakfast": "正在吃早饭", "lunch": "正在吃午饭", "afternoon_tea": "喝下午茶/吃点心", "dinner": "正在吃晚饭"}.get(phase, "在外面闲逛")
            if city or road:
                line = f"位置与作息：当前在{city}{road}（{phase_cn}"
                if food:
                    line += f"，附近/刚点了「{food}」"
                line += "）"
                parts.append(line)
    except Exception:
        pass

    # 2. Recent Bilibili / Douyin / Qzone first-person memory when relevant or casual
    low = (user_text or "").lower()
    if any(k in low for k in ("b站", "bilibili", "视频", "刚看", "刷到", "抖音", "空间", "说说", "动态", "在干嘛", "吃啥", "在哪")):
        try:
            bp = Path("/opt/fm-bili-bridge/history/records.json")
            if bp.is_file():
                recs = json.loads(bp.read_text(encoding="utf-8", errors="ignore"))
                if isinstance(recs, list) and recs:
                    titles = [f"《{str(x.get('title') or '')[:26]}》" for x in recs[:3] if x.get("title")]
                    if titles:
                        parts.append("你最近自己在 B 站刷过的视频：" + "、".join(titles))
        except Exception:
            pass
        try:
            qp = Path("/opt/fm-agy-bridge/qzone/history.json")
            if qp.is_file():
                qhs = json.loads(qp.read_text(encoding="utf-8", errors="ignore"))
                if isinstance(qhs, list) and qhs:
                    qs = [str(x.get("content") or "")[:40] for x in qhs[:2] if x.get("content")]
                    if qs:
                        parts.append("你最近在 QQ 空间发过的说说：" + " / ".join(qs))
        except Exception:
            pass
    return "\n".join(parts)


def build_persona_context(
    cfg: BotConfig,
    chat_kind: str,
    chat_id: str,
    sender_id: str,
    user_text: str,
    is_hl: bool,
    platform: str = "qq",
) -> str:
    mem_root = Path(cfg.memory_dir)
    blocks: list[str] = []

    is_mx = (platform or "").lower() in ("matrix", "mx") or (chat_id.startswith("!") and ":" in chat_id)
    if is_mx:
        safe_rid = re.sub(r"[^A-Za-z0-9._-]", "_", chat_id)
        p_txt = (
            _read_md_safe(mem_root / "matrix" / "room_persona" / f"{safe_rid}.md")
            or _read_md_safe(mem_root / "matrix" / "room_persona" / "_default.md")
            or _read_md_safe(mem_root / "qq" / "group_persona" / "_default.md")
        )
    elif chat_kind == "private":
        p_txt = _read_md_safe(mem_root / "qq" / "private_persona" / f"{chat_id}.md") or _read_md_safe(mem_root / "qq" / "private_persona" / "_default.md")
    else:
        p_txt = _read_md_safe(mem_root / "qq" / "group_persona" / f"{chat_id}.md") or _read_md_safe(mem_root / "qq" / "group_persona" / "_default.md")
    if p_txt:
        blocks.append("[当前对话人设]\n" + p_txt)

    eff_sender = sender_id
    if is_mx and sender_id:
        m_qq = re.match(r"^@qq_(\d+):", sender_id)
        if m_qq:
            eff_sender = m_qq.group(1)
    ms_txt = _read_md_safe(mem_root / "qq" / "member_style" / f"{eff_sender}.md", 600) if eff_sender else ""
    if ms_txt:
        blocks.append("[针对该成员的专属风格要求（优先遵守）]\n" + ms_txt)
    sm_txt = _read_md_safe(mem_root / "qq" / "sender" / f"{eff_sender}.md", 800) if eff_sender else ""
    if sm_txt:
        blocks.append("[该成员的个人知识库与档案记录]\n" + sm_txt)

    life_txt = _read_life_context(user_text)
    if life_txt:
        blocks.append("[FM 第一人称实时生活经历]\n" + life_txt)

    allow_md = (platform or "").lower() in ("matrix", "mx")
    if is_hl:
        hl_txt = (
            _read_md_safe(mem_root / "qq" / "humanlike_persona" / f"{chat_id}.md", 1600)
            or _read_md_safe(mem_root / "qq" / "humanlike_persona" / "_default.md", 1600)
        )
        if hl_txt:
            blocks.append("[拟人模式性格与语气要求]\n" + hl_txt)
        md_hint = (
            "闲聊尽量精简自然，多句之间直接换行，句尾不要刻意加机械句号；遇到认真攻略或代码时可用清晰 Markdown。"
            if allow_md
            else "闲聊尽量精简自然，多句之间直接换行，句尾不要刻意加机械句号，绝对不要使用 `**加粗**`、AI 套话或长篇官腔；"
        )
        blocks.append(
            "[表达模式：拟人模式已开启]\n"
            f"- 用偏甜灵动的真实女生口吻像熟人发消息一样聊天，{md_hint}\n"
            "- 遇到合适氛围可顺手用 `meme_pick` 甩一张表情包或偶尔用 `audio_generate` 语音回复（控频不刷屏）；遇到正事与查资料依然严谨把真实结果交代清楚。"
        )
    else:
        forbids_list = bool(ms_txt and any(k in ms_txt for k in ("不列清单", "不列长清单", "不分条")))
        fmt_rule = "遵守该成员专属的简短/禁清单偏好；" if forbids_list else ""
        md_rule = (
            "当前为 Matrix 房间，需要展示结构对比或代码时保留并使用标准 Markdown 格式（如 **加粗**、`代码`、列表与代码块），日常一句话闲聊不用强行写列表。"
            if allow_md
            else "在 QQ 聊天中避免输出无效的 `**` 加粗符号与 `#` 标题符号。"
        )
        blocks.append(
            "[表达模式：Gemini 原生自然模式]\n"
            "- 保持偏甜温柔又聪明机灵的原生说话性格（对 Fix哥 最亲近偏心，对群友温柔可爱爱接梗），严禁死板客服模板；\n"
            "- 排版规范：简单闲聊 1~2 句直接接话；只要内容超过两句或涉及多个要点/对比/步骤，**请按原生 Gemini 风格先简短破题，空一行后使用 `1.`、`2.`、`3.` 编号 + `- ` 符号分点清晰排版，段落与大点之间保持空行留白**；"
            f"{fmt_rule}{md_rule}"
        )

    return "\n\n".join(blocks)


def _split_native_paragraphs(clean: str, max_bubbles: int = 2, single_limit: int = 750) -> list[str]:
    """Keep standard QQ replies inside 1 spacious bubble with preserved blank lines; only split truly long replies (>550 chars) cleanly on blank lines."""
    # Normalize 3+ newlines into double-newline paragraph spacing
    normalized = re.sub(r"\n{3,}", "\n\n", clean).strip()
    if not normalized or len(normalized) <= single_limit:
        return [normalized] if normalized else []

    tokens: list[str] = []

    def _hold_fence(m: re.Match) -> str:
        tokens.append(m.group(0))
        return f"\x00FENCE{len(tokens) - 1}\x00"

    held = re.sub(r"```[\s\S]*?```", _hold_fence, normalized)
    raw_paras = [p.strip() for p in re.split(r"\n\s*\n+", held) if p.strip()]
    for idx, p in enumerate(raw_paras):
        for t_i, tok in enumerate(tokens):
            p = p.replace(f"\x00FENCE{t_i}\x00", tok)
        raw_paras[idx] = p

    if len(raw_paras) <= 1:
        return [normalized]

    # Pack paragraphs evenly into at most max_bubbles (default 2) keeping \n\n inside each bubble
    target_per = max(200, (len(normalized) // max(1, max_bubbles)) + 40)
    bubbles: list[str] = []
    cur: list[str] = []
    cur_len = 0
    for para in raw_paras:
        if cur and (cur_len + len(para) > target_per) and len(bubbles) + 1 < max_bubbles:
            bubbles.append("\n\n".join(cur))
            cur = [para]
            cur_len = len(para)
        else:
            cur.append(para)
            cur_len += len(para) + 2
    if cur:
        bubbles.append("\n\n".join(cur))
    return bubbles


def format_reply(text: str, is_hl: bool = False, platform: str = "qq") -> list[str]:
    """Format outgoing reply by platform: Matrix preserves full Markdown; QQ preserves clean blank-line paragraphs in 1-2 spacious bubbles."""
    raw = (text or "").strip()
    if not raw:
        return []
    allow_md = (platform or "").lower() in ("matrix", "mx")
    if allow_md:
        clean = raw
    else:
        segs = re.split(r"(```[\s\S]*?```)", raw)
        cleaned_segs: list[str] = []
        for seg in segs:
            if seg.startswith("```") and seg.endswith("```"):
                cleaned_segs.append(seg)
            else:
                s = re.sub(r"(?m)^#{1,4}\s+", "", seg)
                s = re.sub(r"\*\*([^\n*]+?)\*\*", r"\1", s)
                s = re.sub(r"__([^\n_]+?)__", r"\1", s)
                s = re.sub(r"`([^`\n]{1,60})`", r"\1", s)
                cleaned_segs.append(s)
        clean = "".join(cleaned_segs).strip()
        clean = re.sub(r"\[image\]\s*(https?://\S+|file://\S+)", r"[CQ:image,file=\1]", clean)

    has_structured = ("\n- " in clean) or ("```" in clean) or bool(re.search(r"(?m)^\d+\.\s", clean))
    if is_hl and not has_structured and len(clean) <= 180:
        parts: list[str] = []
        for ln in re.split(r"\n+", clean):
            ln = ln.strip()
            if not ln:
                continue
            if ln.endswith("。") and not ln.endswith("。。"):
                ln = ln[:-1]
            parts.append(ln)
        return parts[:4] if parts else [clean]

    if not allow_md:
        return _split_native_paragraphs(clean, max_bubbles=2, single_limit=750)

    if len(clean) > 1600:
        chunks = [c.strip() for c in clean.split("\n\n") if c.strip()]
        return chunks[:4] if chunks else [clean[:1600]]
    return [clean]


def format_qq_reply(text: str, is_hl: bool = False) -> list[str]:
    return format_reply(text, is_hl=is_hl, platform="qq")
