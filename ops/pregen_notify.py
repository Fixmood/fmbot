#!/usr/bin/env python3
"""555赛文预生成结果通知: 新增/失败时给主人排一条 QQ 私聊。

走 fmbot reminders 表 mode='admin_message'，由 ChatBackground.deliver_due
原样发送，发送走 OneBot send_private_msg 并自动归档到 qq_priv_<owner>。
去重: kv_state 记 key，与 reminder 插入同一事务，重跑/重试不会重复通知。
没新增不通知。--dry-run 只打印将要发的文本，不落库。
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
import tomllib
from datetime import datetime, timedelta, timezone
from pathlib import Path

DB_DEFAULT = "/opt/fmbot/data/fmbot.db"
TOML_DEFAULT = "/opt/fmbot/legacy-runtime/config.toml"
CHINA = timezone(timedelta(hours=8))


def parse_output(text: str) -> tuple[dict[str, str], str]:
    """返回 ({date: title} 新增, 覆盖到的最大日期)。"""
    published: dict[str, str] = {}
    coverage = ""
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        date = str(row.get("date") or "")
        if not date:
            continue
        coverage = max(coverage, date)
        if row.get("status") == "published":
            published[date] = str(row.get("title") or "")
    return published, coverage


def _fmt_date(date: str) -> str:
    try:
        d = datetime.strptime(date, "%Y-%m-%d")
        return f"{d.month}月{d.day}日"
    except ValueError:
        return date


def build(result: str, published: dict[str, str], coverage: str,
          today: str) -> tuple[str, str] | None:
    """返回 (去重key, 私聊文本)；无需通知返回 None。"""
    dates = sorted(published)
    titles = "、".join(f"《{published[d]}》" for d in dates if published[d])
    if result == "ok":
        if not dates:
            return None
        text = f"老大，555赛文补好了：新增{len(dates)}篇，覆盖到{_fmt_date(coverage)}。"
        if titles:
            text += titles
        return "555pregen:pub:" + ",".join(dates), text
    # failed
    text = "老大，555赛文预生成失败了，重试3次没成。"
    if dates:
        text += f"这次新增了{len(dates)}篇"
        if titles:
            text += f"（{titles}）"
        text += "，但没补满。"
    if coverage:
        text += f"目前赛文备到{_fmt_date(coverage)}。"
    text += "明天凌晨会自动再补，也可以让我看看日志。"
    return f"555pregen:fail:{today}", text


def owner_id(toml_path: str) -> str:
    cfg = tomllib.loads(Path(toml_path).read_text(encoding="utf-8", errors="ignore"))
    return str(cfg["driver"]["qq"]["superusers"][0])


def enqueue(db_path: str, owner: str, key: str, text: str) -> str:
    """原子去重+入队。返回 queued / duplicate。"""
    now = time.time()
    conn = sqlite3.connect(db_path, timeout=30)
    try:
        conn.execute("BEGIN IMMEDIATE")
        cur = conn.execute(
            "INSERT OR IGNORE INTO kv_state(key,value,updated_at) VALUES(?,?,?)",
            (key, text, now),
        )
        if not cur.rowcount:
            conn.rollback()
            return "duplicate"
        conn.execute(
            "INSERT INTO reminders(room,sender_id,body,due_at,ready_at,mode) "
            "VALUES(?,?,?,?,?,'admin_message')",
            (f"qq_priv_{owner}", owner, text, now, now),
        )
        conn.commit()
        return "queued"
    finally:
        conn.close()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--result", choices=["ok", "failed"], required=True)
    ap.add_argument("--output", required=True, help="预生成输出文件(可含多次尝试)")
    ap.add_argument("--db", default=DB_DEFAULT)
    ap.add_argument("--toml", default=TOML_DEFAULT)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    published, coverage = parse_output(
        Path(args.output).read_text(encoding="utf-8", errors="ignore"))
    today = datetime.now(CHINA).strftime("%Y-%m-%d")
    built = build(args.result, published, coverage, today)
    if built is None:
        print("notify: no new articles, skip")
        return 0
    key, text = built
    if args.dry_run:
        print(f"notify dry-run key={key}")
        print(f"notify dry-run text={text}")
        return 0
    status = enqueue(args.db, owner_id(args.toml), key, text)
    print(f"notify: {status} key={key}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
