"""Rich media & domain bridge helpers: Typst PNG render, Fish TTS, Memes & domain stats."""
from __future__ import annotations

import base64
import hashlib
import json
import random
import re
import sqlite3
import tempfile
import time
from pathlib import Path
from urllib.parse import quote
from urllib.request import Request, urlopen

from .config import BotConfig, CredentialVault


def render_typst_png(code: str) -> bytes:
    """Compile Typst markup to PNG bytes with Chinese font fallback."""
    import typst

    raw = (code or "").strip()
    if not raw:
        raise ValueError("typst code cannot be empty")
    if "#set text(" not in raw and "#set page(" not in raw:
        header = '#set page(width: auto, height: auto, margin: 14pt, fill: white)\n#set text(font: ("WenQuanYi Zen Hei", "Noto Sans CJK SC", "DejaVu Sans"), size: 12pt)\n'
        raw = header + raw
    elif "#set text(" not in raw:
        raw = '#set text(font: ("WenQuanYi Zen Hei", "Noto Sans CJK SC", "DejaVu Sans"))\n' + raw
    with tempfile.NamedTemporaryFile(suffix=".typ", delete=True) as tf:
        tf.write(raw.encode("utf-8"))
        tf.flush()
        out = typst.compile(tf.name, format="png", ppi=144.0)
    if isinstance(out, list):
        return out[0] if out else b""
    return bytes(out or b"")


def generate_fish_tts(cfg: BotConfig, vault: CredentialVault, text: str) -> bytes:
    """Synthesize speech audio bytes via Fish Audio TTS."""
    key = (vault.fish_api_key or "").strip()
    if not key:
        raise RuntimeError("fish_api_key not configured in vault")
    clean = (text or "").strip()[:1000]
    if not clean:
        raise ValueError("audio text cannot be empty")
    payload = {
        "text": clean,
        "reference_id": cfg.fish_voice,
        "format": "mp3",
    }
    req = Request(
        cfg.fish_url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
            "model": cfg.fish_model,
        },
        method="POST",
    )
    with urlopen(req, timeout=60.0) as resp:
        return resp.read()


EDGE_TTS_VOICE = "zh-CN-XiaoyiNeural"  # 活泼年轻女声，贴 FM 人设


def generate_edge_tts(text: str, voice: str = EDGE_TTS_VOICE) -> bytes:
    """Synthesize speech mp3 bytes via Microsoft Edge TTS (free, no key)."""
    clean = (text or "").strip()[:1000]
    if not clean:
        raise ValueError("audio text cannot be empty")

    async def _collect() -> bytes:
        import edge_tts

        chunks = []
        async for chunk in edge_tts.Communicate(clean, voice).stream():
            if chunk.get("type") == "audio" and chunk.get("data"):
                chunks.append(chunk["data"])
        return b"".join(chunks)

    import asyncio
    import threading

    box: dict = {}

    def _run():
        try:
            box["raw"] = asyncio.run(_collect())
        except BaseException as exc:  # noqa: BLE001
            box["error"] = exc

    t = threading.Thread(target=_run, daemon=True)
    t.start()
    t.join(timeout=60)
    if "error" in box:
        raise RuntimeError(f"edge-tts failed: {box['error']}")
    raw = box.get("raw") or b""
    if not raw:
        raise RuntimeError("edge-tts returned no audio")
    return raw


def pick_meme_bytes(cfg: BotConfig, query: str = "") -> dict:
    """Pick a sticker/meme matching mood or description from memes.json & resolve its file bytes."""
    mf = Path(cfg.memes_file)
    if not mf.is_file():
        return {"ok": False, "error": "memes.json not found"}
    try:
        items = json.loads(mf.read_text(encoding="utf-8", errors="ignore"))
    except Exception as exc:
        return {"ok": False, "error": f"invalid memes.json: {exc}"}
    if not isinstance(items, list) or not items:
        return {"ok": False, "error": "memes library empty"}

    q = (query or "").strip().lower()
    matched = [
        it for it in items
        if isinstance(it, dict) and (not q or q in str(it.get("mood") or "").lower() or q in str(it.get("desc") or "").lower())
    ]
    pool = matched if matched else items
    chosen = random.choice(pool[:12] if matched else pool)
    fid = str(chosen.get("file_id") or "").strip()
    if not fid:
        return {"ok": False, "error": "selected meme missing file_id"}

    dbp = Path(cfg.legacy_db_path)
    if not dbp.is_file():
        return {"ok": False, "error": "legacy media DB not available"}
    conn = sqlite3.connect(str(dbp), timeout=3.0)
    try:
        row = conn.execute("SELECT mime_type, path FROM media_files WHERE file_id=?", (fid,)).fetchone()
    finally:
        conn.close()
    if not row:
        return {"ok": False, "error": f"meme file_id {fid} not in media_files"}
    mime, rel = str(row[0] or "image/webp"), str(row[1] or "")
    fp = Path(cfg.legacy_media_root) / rel
    if not fp.is_file():
        return {"ok": False, "error": "meme file missing on disk"}
    return {
        "ok": True,
        "mood": chosen.get("mood", ""),
        "desc": chosen.get("desc", ""),
        "mime": mime,
        "bytes": fp.read_bytes(),
    }


def report_domain_event(
    cfg: BotConfig,
    platform: str,
    group_id: str,
    sender_id: str,
    sender_name: str,
    text: str,
    message_id: str = "",
    group_name: str = "",
) -> None:
    """Best-effort async-safe telemetry push to fm-domain /events/message so dashboards & daily reports stay live."""
    try:
        payload = {
            "platform": platform,
            "message_id": message_id or f"fm_{int(time.time() * 1000)}",
            "group_id": str(group_id or ""),
            "group_name": str(group_name or ""),
            "sender_id": str(sender_id or ""),
            "sender_name": str(sender_name or ""),
            "text": (text or "")[:1000],
            "occurred_at": time.time(),
            "image_urls": [],
        }
        req = Request(
            cfg.domain_url.rstrip("/") + "/events/message",
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urlopen(req, timeout=1.5):
            pass
    except Exception:
        pass


def fetch_bytes(url: str, timeout_s: float = 12.0) -> tuple[bytes, str]:
    req = Request(url, headers={"User-Agent": "FMBot/1.0"})
    with urlopen(req, timeout=timeout_s) as resp:
        return resp.read(12 * 1024 * 1024), (resp.headers.get_content_type() or "application/octet-stream")


def to_cq_image(raw: bytes) -> str:
    return "[CQ:image,file=base64://" + base64.b64encode(raw).decode("ascii") + "]"


def to_cq_record(raw: bytes) -> str:
    return "[CQ:record,file=base64://" + base64.b64encode(raw).decode("ascii") + "]"


def archive_image(cfg: BotConfig, data: bytes) -> str:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        mime = "image/png"
    elif data.startswith(b"\xff\xd8\xff"):
        mime = "image/jpeg"
    elif data.startswith((b"GIF87a", b"GIF89a")):
        mime = "image/gif"
    elif data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        mime = "image/webp"
    else:
        return ""
    if len(data) > 8 * 1024 * 1024 or not Path(cfg.legacy_db_path).is_file():
        return ""
    digest = hashlib.sha256(data).hexdigest()
    fid = "fm_archive_" + digest
    relative = Path("media") / "fmbot_archive" / fid
    target = Path(cfg.legacy_media_root) / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    if not target.is_file():
        with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as temporary:
            temp_path = Path(temporary.name)
            try:
                temporary.write(data)
                temporary.close()
                temp_path.replace(target)
            finally:
                temp_path.unlink(missing_ok=True)
    now = int(time.time())
    with sqlite3.connect(cfg.legacy_db_path, timeout=5) as conn:
        conn.execute(
            "INSERT OR IGNORE INTO media_files "
            "(file_id,digest,mime_type,path,size_bytes,created_at_unix,last_used_at_unix) VALUES(?,?,?,?,?,?,?)",
            (fid, digest, mime, str(relative), len(data), now, now),
        )
    return "media:" + fid


def read_archived_image(cfg: BotConfig, media_ref: str) -> bytes:
    """Read back bytes archived by archive_image() from its media:fm_archive_<sha256> ref."""
    match = re.fullmatch(r"media:(fm_archive_[0-9a-f]{64})", (media_ref or "").strip())
    if not match:
        return b""
    target = Path(cfg.legacy_media_root) / "media" / "fmbot_archive" / match.group(1)
    try:
        if not target.is_file() or target.stat().st_size > 8 * 1024 * 1024:
            return b""
        return target.read_bytes()
    except OSError:
        return b""
