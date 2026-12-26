#!/usr/bin/env python3
"""Daily read-only self-audit for FMBot: aggregates real tool errors, slow traces, and active sentinel alerts."""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from datetime import datetime
from pathlib import Path

DB_PATH = Path("/opt/fmbot/data/fmbot.db")
SENTINEL_STATE = Path("/opt/fm-agy-bridge/sentinel_state.json")
OUT_MD = Path("/opt/fmbot/data/workspace/daily_audit_latest.md")


def _send_owner_qq(text: str) -> bool:
    sys.path.insert(0, "/opt/fm-agy-bridge")
    import sentinel
    return bool(sentinel.send_owner_qq(text))


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true", help="Write report & print summary without sending QQ")
    parser.add_argument("--hours", type=float, default=24.0)
    args = parser.parse_args()

    since_ts = time.time() - max(1.0, float(args.hours)) * 3600.0
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M")

    conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=15)
    err_rows = conn.execute(
        """
        SELECT tool, substr(COALESCE(error,''), 1, 80) AS err, COUNT(*) AS cnt,
               MAX(datetime(created_at, 'unixepoch', 'localtime')) AS last_at
        FROM tool_calls
        WHERE created_at >= ? AND ok = 0
          AND tool != 'typing_query'
        GROUP BY tool, err
        ORDER BY cnt DESC, last_at DESC
        LIMIT 8
        """,
        (since_ts,),
    ).fetchall()

    slow_rows = conn.execute(
        """
        SELECT datetime(created_at, 'unixepoch', 'localtime'), conv_key, duration_ms,
               substr(COALESCE(prompt,''), 1, 45), steps_json
        FROM traces
        WHERE created_at >= ? AND duration_ms >= 25000
        ORDER BY duration_ms DESC
        LIMIT 5
        """,
        (since_ts,),
    ).fetchall()
    conn.close()

    alerts: list[tuple[str, str]] = []
    if SENTINEL_STATE.is_file():
        try:
            st = json.loads(SENTINEL_STATE.read_text(encoding="utf-8", errors="ignore"))
            for k, v in (st.get("active") or {}).items():
                msg = str(v.get("msg") if isinstance(v, dict) else v)
                if msg:
                    alerts.append((str(k), msg))
        except Exception:
            pass

    items: list[dict] = []
    for k, msg in alerts:
        items.append({"kind": "alert", "title": msg, "detail": f"sentinel key={k}"})
    for tool, err, cnt, last_at in err_rows:
        short_err = (err or "failed").strip()
        items.append({
            "kind": "tool_error",
            "title": f"工具 `{tool}` 近{int(args.hours)}h失败 {cnt} 次：{short_err[:55]}",
            "detail": f"last_at={last_at}, error={short_err}",
        })
    for dt_s, ck, dur_ms, phead, sjson in slow_rows[:3]:
        tools_used = []
        try:
            for st in json.loads(sjson or "[]"):
                if isinstance(st, dict) and st.get("tool"):
                    tools_used.append(str(st["tool"]))
        except Exception:
            pass
        t_lbl = "、".join(tools_used[:4]) or "纯推理"
        items.append({
            "kind": "slow",
            "title": f"超慢回复 {dur_ms/1000:.1f}s（{t_lbl}）：{(phead or '').strip()[:24]}",
            "detail": f"at={dt_s}, conv={ck}, tools={tools_used}",
        })

    # Write full archive for FM workspace_read('daily_audit_latest.md')
    md_lines = [
        f"# FM 每日自查简报（{now_str}）",
        "",
        f"统计窗口：过去 {int(args.hours)} 小时。共发现 {len(items)} 项待关注事项。",
        "",
    ]
    if not items:
        md_lines.append("当前一切正常：无活跃告警、无异常工具报错、无超过 25s 的慢回复。")
    else:
        for idx, it in enumerate(items, 1):
            md_lines.append(f"{idx}. **[{it['kind']}]** {it['title']}")
            md_lines.append(f"   - {it['detail']}")
    OUT_MD.parent.mkdir(parents=True, exist_ok=True)
    OUT_MD.write_text("\n".join(md_lines) + "\n", encoding="utf-8")

    if not items:
        print(f"[{now_str}] daily_audit clean (0 issues)")
        return 0

    top = items[:3]
    msg_lines = [f"FM 每日自查简报（{now_str}）"]
    for idx, it in enumerate(top, 1):
        msg_lines.append(f"{idx}. {it['title']}")
    if len(items) > 3:
        msg_lines.append(f"（另有 {len(items)-3} 项已归档至工作区 daily_audit_latest.md）")
    msg_lines.append("回复「修第几条」我可直接查工作区日志并尝试修复跑单测。")
    brief = "\n".join(msg_lines)
    print(brief)

    if args.dry_run:
        return 0
    ok = _send_owner_qq(brief)
    print(f"[daily_audit] sent_owner_qq={ok}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
