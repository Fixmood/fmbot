"""做梦日记插件的 FM 宿主注入：既有 dream.json 数据、B站/说说/日报/追番素材、核心模型。

数据文件与后台卡共用同一份（桥端 /dream/state 读它），插件生成写回同一格式，
后台卡与手动生成入口不变。桥端自动生成保留为幂等备份，账本同文件不重复。
"""
from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import threading
import time
from pathlib import Path

from .plugin_api import PluginContext

_DREAM_FILE = Path(os.environ.get("FM_DREAM_FILE", "/opt/fm-bili-bridge/dream.json"))
_BILI_DIR = Path(os.environ.get("FM_BILI_DIR", "/opt/fm-bili-bridge"))
_QZONE_HISTORY = Path(os.environ.get("FM_QZONE_HISTORY", "/opt/fm-agy-bridge/qzone/history.json"))
_DOMAIN_DB = Path(os.environ.get("FM_DOMAIN_DB", "/opt/fm-domain/data/fm-domain.sqlite3"))
_DEFAULT_CFG = {"enabled": True, "sleep_start": "23:30", "sleep_end": "07:30"}


class _DreamFileStore:
    def __init__(self):
        self._lock = threading.Lock()

    def load(self) -> dict:
        try:
            data = json.loads(_DREAM_FILE.read_text(encoding="utf-8"))
        except Exception:
            data = {}
        if not isinstance(data, dict):
            data = {}
        cfg = dict(_DEFAULT_CFG)
        if isinstance(data.get("config"), dict):
            cfg.update({k: data["config"][k] for k in _DEFAULT_CFG if k in data["config"]})
        return {"config": cfg,
                "items": data.get("items") if isinstance(data.get("items"), list) else [],
                "meta": data.get("meta") if isinstance(data.get("meta"), dict) else {}}

    def save(self, data: dict) -> None:
        with self._lock:
            tmp = _DREAM_FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            tmp.replace(_DREAM_FILE)


def _load_json(path: Path, default):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, type(default)) else default
    except Exception:
        return default


def dream_materials(wake_date: str) -> tuple[list[str], list[str]]:
    """入睡日真实经历素材：B站高分足迹 / QQ空间说说 / 群日报话题 / 追番 / 口味。"""
    wake_ts = time.mktime(time.strptime(wake_date + " 12:00:00", "%Y-%m-%d %H:%M:%S"))
    sleep_date = time.strftime("%Y-%m-%d", time.localtime(wake_ts - 86400))
    lines: list[str] = []
    summary: list[str] = []
    recs = _load_json(_BILI_DIR / "history" / "records.json", [])
    if isinstance(recs, dict):
        recs = recs.get("records") or []
    day_recs = [r for r in recs if isinstance(r, dict) and r.get("date_str") == sleep_date]
    pool = day_recs or [r for r in recs if isinstance(r, dict)
                        and wake_ts - float(r.get("ts") or 0) <= 3 * 86400]
    scored = sorted([r for r in pool if r.get("score") is not None],
                    key=lambda r: float(r.get("score") or 0), reverse=True)
    for r in (scored[:4] or pool[:4]):
        lines.append(f"B站刷到 @{r.get('author')}《{str(r.get('title') or '')[:60]}》"
                     f"（{r.get('score', '未打分')}分，{r.get('mood') or ''}）{r.get('comment') or r.get('pick_reason') or ''}")
    if pool:
        summary.append(f"B站足迹{len(day_recs) or len(pool)}条")
    qz = _load_json(_QZONE_HISTORY, [])
    if isinstance(qz, list):
        day_qz = [q for q in qz if isinstance(q, dict) and str(q.get("time_str") or "").startswith(sleep_date)]
        for q in day_qz[-3:]:
            lines.append(f"发了条QQ空间说说：{str(q.get('content') or '')[:80]}")
        if day_qz:
            summary.append(f"QQ空间说说{len(day_qz)}条")
    try:
        conn = sqlite3.connect(f"file:{_DOMAIN_DB}?mode=ro&immutable=1", uri=True, timeout=3)
        rows = conn.execute(
            "SELECT group_name, topics_json FROM group_digests WHERE platform='qq' AND day=? "
            "ORDER BY msg_count DESC LIMIT 3", (sleep_date,)).fetchall()
        conn.close()
        for gname, topics_json in rows:
            try:
                topics = json.loads(topics_json or "[]")
            except Exception:
                topics = []
            if topics:
                lines.append(f"群「{gname}」昨天聊了：{'、'.join(str(t)[:40] for t in topics[:4])}")
                summary.append(f"群日报话题（{gname}）")
    except Exception:
        pass
    bangumi = _load_json(_BILI_DIR / "bangumi.json", {})
    for item in (bangumi.get("items") or [])[:3] if isinstance(bangumi, dict) else []:
        mem = (item.get("memory") or [])[:1]
        if mem:
            lines.append(f"追番《{item.get('title')}》看到第{mem[0].get('ep_title')}话：{str(mem[0].get('review') or '')[:70]}")
            summary.append(f"追番《{item.get('title')}》")
    profile = _load_json(_BILI_DIR / "profile.json", {})
    prof = str(profile.get("summary") or "") if isinstance(profile, dict) else ""
    if prof:
        lines.append(f"最近口味：{prof[:80]}")
    return lines, summary


def dream_context(cfg, react, config, data_dir, kv) -> PluginContext:
    config = {**config, "persona": "FM（聪明接地气、带点小迷妹气质的群聊少女）"}

    async def llm(system: str, user: str) -> str:
        resp = await asyncio.to_thread(
            react.llm.chat,
            [{"role": "system", "content": system}, {"role": "user", "content": user}],
            tier="smart", timeout_s=75.0)
        return str((resp or {}).get("content") or "")

    return PluginContext(
        plugin_id="dream-diary", config=config, data_dir=data_dir, kv=kv,
        services={"dream_store": _DreamFileStore()},
        llm=llm, materials=dream_materials,
        logger=lambda m: print("[fmbot-dream] " + m.removeprefix("[plugin:dream-diary] "), flush=True))
