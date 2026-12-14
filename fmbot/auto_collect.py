"""群里好图自动收集：纯规则筛选，静默入库，绝不发群消息。

挂在 onebot 图片归档之后：图已落盘归档，这里只判断质量并登记进
saved_images（关键词「自动收集」，后台图库可看可删，群里也能
「自动收集.jpg」取图）。来源/尺寸/标签记 auto_collect_log，
管理员删掉登记后同 sha 不会再被自动收回来。

筛选（宁缺毋滥，截图/表情包/小图不收）：
- 格式仅 jpeg/png/webp（gif 多为表情动图，不收）
- 大小 40KB–8MB；短边 ≥480、长边 ≥800、像素 ≥60 万
- 长宽比 ≤2.2；手机截图常见分辨率与竖长 PNG 直接排除
- 消息带「截图/聊天记录/二维码/付款/身份证/成绩」等字样不收
- 已有视觉打标为文字截图/表情包的不收（store 侧查 saved_image_tags）
限额：每群滚动 24h ≤20 张、1h ≤6 张（store.auto_collect_image 原子判定）。
开关：全局 kv ``auto_collect:global`` + 每群 ``auto_collect:<room>``，
默认开；本群存图关闭时自动收集一并停（让给彼方时不偷偷收图）。
"""
from __future__ import annotations

import re
import struct

AUTO_COLLECT_KEYWORD = "自动收集"
AUTO_COLLECT_DAILY_LIMIT = 20
AUTO_COLLECT_HOURLY_LIMIT = 6
MIN_SIZE_BYTES = 40_000
MAX_SIZE_BYTES = 8 * 1024 * 1024
MIN_SHORT_EDGE = 480
MIN_LONG_EDGE = 800
MIN_PIXELS = 600_000
MAX_ASPECT = 2.2

# 手机/桌面截图常见分辨率（宽,高）与转置
_SCREENSHOT_DIMS = {
    (1080, 1920), (1080, 2340), (1080, 2400), (1080, 2460), (1080, 2520),
    (1170, 2532), (1179, 2556), (1284, 2778), (1290, 2796), (1206, 2622),
    (1320, 2868), (1440, 2560), (1440, 3088), (1440, 3120), (1440, 3200),
    (750, 1334), (828, 1792), (1125, 2436), (1242, 2688), (720, 1280),
    (720, 1600), (1220, 2712), (1264, 2780), (1240, 2772), (1080, 2160),
}
_TEXT_BLOCK = ("截图", "聊天记录", "二维码", "付款", "收款", "身份证",
               "成绩单", "工资", "银行卡", "验证码", "密码", "聊天截图")


def image_dimensions(data: bytes) -> tuple[str, int, int]:
    """Parse (format, width, height) from image headers; ('',0,0) if unknown."""
    if not data:
        return "", 0, 0
    if data.startswith(b"\x89PNG\r\n\x1a\n") and len(data) >= 24:
        width, height = struct.unpack(">II", data[16:24])
        return "png", width, height
    if data.startswith((b"GIF87a", b"GIF89a")) and len(data) >= 10:
        width, height = struct.unpack("<HH", data[6:10])
        return "gif", width, height
    if data.startswith(b"\xff\xd8"):
        pos = 2
        while pos + 9 < len(data):
            if data[pos] != 0xFF:
                pos += 1
                continue
            marker = data[pos + 1]
            if marker in (0xD8, 0xD9) or 0xD0 <= marker <= 0xD7 or marker == 0x01:
                pos += 2
                continue
            seg_len = struct.unpack(">H", data[pos + 2:pos + 4])[0]
            if seg_len < 2:
                break
            if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
                          0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                height, width = struct.unpack(">HH", data[pos + 5:pos + 9])
                return "jpeg", width, height
            pos += 2 + seg_len
        return "jpeg", 0, 0
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP" and len(data) >= 30:
        chunk = data[12:16]
        if chunk == b"VP8X":
            width = int.from_bytes(data[24:27], "little") + 1
            height = int.from_bytes(data[27:30], "little") + 1
            return "webp", width, height
        if chunk == b"VP8L" and len(data) >= 25:
            bits = int.from_bytes(data[21:25], "little")
            return "webp", (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
        if chunk == b"VP8 " and len(data) >= 30:
            width = struct.unpack("<H", data[26:28])[0] & 0x3FFF
            height = struct.unpack("<H", data[28:30])[0] & 0x3FFF
            return "webp", width, height
        return "webp", 0, 0
    return "", 0, 0


def evaluate_image(data: bytes, text_hint: str = "") -> dict:
    """Quality gate. Returns {ok, reason, format, width, height, size, tags}."""
    fmt, width, height = image_dimensions(data or b"")
    size = len(data or b"")
    out = {"ok": False, "reason": "", "format": fmt, "width": width,
           "height": height, "size": size, "tags": []}
    hint = re.sub(r"\s+", "", text_hint or "")
    if any(word in hint for word in _TEXT_BLOCK):
        out["reason"] = "sensitive_text_hint"
        return out
    if fmt not in ("jpeg", "png", "webp"):
        out["reason"] = f"format:{fmt or 'unknown'}"
        return out
    if size < MIN_SIZE_BYTES:
        out["reason"] = "too_small_bytes"
        return out
    if size > MAX_SIZE_BYTES:
        out["reason"] = "too_large_bytes"
        return out
    if not width or not height:
        out["reason"] = "unknown_dimensions"
        return out
    short, long_ = min(width, height), max(width, height)
    if short < MIN_SHORT_EDGE or long_ < MIN_LONG_EDGE or width * height < MIN_PIXELS:
        out["reason"] = "too_small_pixels"
        return out
    if (width, height) in _SCREENSHOT_DIMS or (height, width) in _SCREENSHOT_DIMS:
        out["reason"] = "screenshot_dimensions"
        return out
    if long_ / short > MAX_ASPECT:
        out["reason"] = "extreme_aspect"
        return out
    if fmt == "png" and height > width and height / width >= 1.95:
        out["reason"] = "screenshot_like_png"
        return out
    # 极低码率多为纯色截图/压缩表情包；真实照片 jpeg/webp 远高于此。
    if fmt in ("jpeg", "webp") and size / (width * height) < 0.02:
        out["reason"] = "flat_low_bitrate"
        return out
    orientation = "横图" if width > height * 1.1 else "竖图" if height > width * 1.1 else "方图"
    tags = ["自动收集", orientation, f"{width}x{height}"]
    if long_ >= 1600:
        tags.append("高清")
    out.update(ok=True, reason="ok", tags=tags)
    return out


# --- 开关（后台 + 群内命令，落 kv_state 重启不丢） ---
_AUTO_SWITCH = {
    "自动收集开": True, "自动收集开启": True, "开启自动收集": True, "打开自动收集": True,
    "自动收集关": False, "自动收集关闭": False, "关闭自动收集": False, "关掉自动收集": False,
}


def auto_collect_switch_command(text: str):
    """Parse 自动收集开关 command; returns True/False/'status'/None (exact match)."""
    compact = re.sub(r"\s+", "", text or "").casefold()
    compact = re.sub(r"^@?fm[,，:：]?", "", compact)
    if compact in _AUTO_SWITCH:
        return _AUTO_SWITCH[compact]
    if compact == "自动收集状态":
        return "status"
    return None


def auto_collect_global_enabled(store) -> bool:
    return store.get_kv("auto_collect:global", "1") != "0"


def auto_collect_group_enabled(store, room: str) -> bool:
    return store.get_kv(f"auto_collect:{room}", "1") != "0"


def auto_collect_enabled(store, room: str) -> bool:
    """Global AND per-group AND 本群存图未关闭。"""
    if store.get_kv(f"saved_image:{room}", "1") == "0":
        return False
    return auto_collect_global_enabled(store) and auto_collect_group_enabled(store, room)
