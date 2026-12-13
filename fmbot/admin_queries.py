"""Read-only analytics & search queries against FMBot StateStore for FM Studio."""
from __future__ import annotations

import html
import json
import math
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from .store import StateStore

TZ_LOCAL = timezone(timedelta(hours=8))
WEEKDAYS = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")


def parse_conv_key(conv_key: str) -> tuple[str, str, str]:
    ck = str(conv_key or "").strip()
    if ck.startswith("qq_group_"):
        return "PlatformQQ", "ChatGroup", ck[len("qq_group_"):]
    if ck.startswith("qq_priv_"):
        return "PlatformQQ", "ChatPrivate", ck[len("qq_priv_"):]
    if ck.startswith("mx_room_"):
        return "PlatformMatrix", "ChatGroup", ck[len("mx_room_"):]
    return "PlatformQQ", "ChatGroup", ck


def chat_id_to_convs(chat_id: str) -> list[str]:
    cid = str(chat_id or "").strip()
    if not cid:
        return []
    return [f"qq_group_{cid}", f"qq_priv_{cid}", f"mx_room_{cid}", cid]


def _decode(v: object) -> str:
    out = html.unescape(str(v or ""))
    return html.unescape(out) if "&amp;" in out else out

def _like(q: str) -> str:
    return "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"

def _iso_utc(ts: float) -> str:
    try:
        return datetime.fromtimestamp(float(ts), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except Exception:
        return ""


def _day_window(days: int) -> tuple[int, float, list[str]]:
    d = max(1, min(90, int(days or 14)))
    now_local = datetime.now(tz=TZ_LOCAL)
    today = now_local.date()
    dates = [(today - timedelta(days=i)).strftime("%Y-%m-%d") for i in range(d - 1, -1, -1)]
    start_local = datetime.strptime(dates[0], "%Y-%m-%d").replace(tzinfo=TZ_LOCAL)
    return d, start_local.timestamp(), dates


def _percentile(sorted_vals: list[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    idx = (len(sorted_vals) - 1) * (pct / 100.0)
    lo = int(math.floor(idx))
    hi = min(len(sorted_vals) - 1, lo + 1)
    frac = idx - lo
    return sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac


class AdminQueryService:
    def __init__(self, store: StateStore):
        self.store = store

    def overview_stats(self) -> dict[str, Any]:
        with self.store._conn_ro() as c:
            dedupe = "NOT (conv_key LIKE 'mx_room_%' AND sender_id LIKE '@qq_%')"
            total = c.execute(f"SELECT COUNT(*) FROM room_logs WHERE {dedupe}").fetchone()[0]
            bot_msgs = c.execute(f"SELECT COUNT(*) FROM room_logs WHERE sender_name='FM' AND {dedupe}").fetchone()[0]
            last_row = c.execute("SELECT MAX(created_at) FROM room_logs").fetchone()
            last_ts = float(last_row[0] or 0.0) if last_row else 0.0
            since_7d = time.time() - 7 * 86400
            senders_7d = c.execute(
                "SELECT COUNT(DISTINCT sender_id) FROM room_logs WHERE created_at >= ? AND sender_name != 'FM' AND sender_id != ''",
                (since_7d,),
            ).fetchone()[0]
        return {
            "messages": int(total),
            "bot_messages": int(bot_msgs),
            "senders": int(senders_7d),
            "last_at": _iso_utc(last_ts)[:19] if last_ts else "",
        }

    def query_messages(
        self,
        q: str = "",
        chat: str = "",
        days: int = 0,
        limit: int = 100,
        offset: int = 0,
        bot_only: bool = False,
        has_images: bool = False,
    ) -> dict[str, Any]:
        lim = max(1, min(200, int(limit or 100)))
        off = max(0, int(offset or 0))
        clauses = ["1=1"]
        params: list[Any] = []
        if chat:
            convs = chat_id_to_convs(chat)
            clauses.append(f"conv_key IN ({','.join('?' for _ in convs)})")
            params.extend(convs)
        if days > 0:
            clauses.append("created_at >= ?")
            params.append(time.time() - int(days) * 86400)
        if has_images:
            clauses.append("image_urls != '[]'")
        if bot_only:
            clauses.append("sender_name='FM'")
        if q:
            clauses.append("(content LIKE ? ESCAPE '\\' OR sender_name LIKE ? ESCAPE '\\')")
            params.extend([_like(q), _like(q)])
        where = " WHERE " + " AND ".join(clauses)
        with self.store._conn_ro() as c:
            total = int(c.execute("SELECT COUNT(*) FROM room_logs" + where, tuple(params)).fetchone()[0])
            rows_raw = c.execute(
                "SELECT id, conv_key, sender_id, sender_name, content, created_at, image_urls FROM room_logs"
                + where
                + " ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?",
                tuple(params) + (lim, off),
            ).fetchall()
        rows: list[dict[str, Any]] = []
        for r in rows_raw:
            plat, kind, cid = parse_conv_key(str(r["conv_key"]))
            sname = str(r["sender_name"] or "")
            is_bot = 1 if sname == "FM" else 0
            image_urls = str(r["image_urls"] or "[]")
            images = [{"id": token[6:]} if token.startswith("media:") else {"src": token}
                      for token in json.loads(image_urls) if token.startswith(("media:", "https://", "http://"))]
            rows.append({
                "id": int(r["id"]),
                "platform_key": plat,
                "kind_key": kind,
                "chat_id": cid,
                "sender_id": str(r["sender_id"] or ""),
                "sender_username": _decode(sname) or str(r["sender_id"] or ""),
                "is_bot": is_bot,
                "body_text": _decode(r["content"]),
                "recorded_at": _iso_utc(float(r["created_at"] or 0.0)),
                "image_urls": image_urls,
                "images": images,
            })
        return {"rows": rows, "count": len(rows), "total": total, "limit": lim, "offset": off}

    def context_messages(self, chat: str = "", ts: str = "", sender: str = "",
                         prompt: str = "", span: int = 25, duration_ms: int = 0) -> dict[str, Any]:
        """按轨迹触发时间定位原消息：ts 为轨迹完成时间（epoch 秒），
        在 [ts-耗时-300s, ts+5s] 窗口内按发送者+文本包含+时间接近打分选目标，
        返回目标前后各 span 条（与 query_messages 同行格式）+ target_id。"""
        import re as _re
        try:
            trace_ts = float(ts or 0)
        except (TypeError, ValueError):
            trace_ts = 0.0
        span_n = max(5, min(60, int(span or 25)))
        convs = chat_id_to_convs(chat)
        if not convs or trace_ts <= 0:
            return {"rows": [], "count": 0, "total": 0, "context": True,
                    "error": "缺少会话或轨迹时间，无法定位原消息"}
        lo = trace_ts - (max(0, int(duration_ms or 0)) / 1000 + 300)
        hi = trace_ts + 5
        def norm(v: object) -> str:
            t = _re.sub(r"\[CQ:[^\]]*\]", "", str(v or ""))
            t = _re.sub(r"^\[引用[^\]]*\]\s*", "", t)
            return _re.sub(r"\s+", "", t).strip().lower()
        nprompt = norm(prompt)
        placeholders = ",".join("?" for _ in convs)
        with self.store._conn_ro() as c:
            cands = c.execute(
                f"SELECT id, conv_key, sender_id, sender_name, content, created_at, image_urls FROM room_logs "
                f"WHERE conv_key IN ({placeholders}) AND created_at BETWEEN ? AND ? AND sender_name!='FM' "
                f"ORDER BY created_at DESC LIMIT 300",
                tuple(convs) + (lo, hi),
            ).fetchall()
            best = None
            best_score = -1.0
            trigger_ts = trace_ts - max(0, int(duration_ms or 0)) / 1000
            for r in cands:
                score = 0.0
                if sender and str(r["sender_id"] or "") == str(sender):
                    score += 3
                nc = norm(r["content"])
                if nprompt and len(nc) >= 2 and (nc in nprompt or nprompt[:60] in nc):
                    score += 5
                # 时间越接近触发时刻越好（窗口内归一化，最多 +1）
                score += max(0.0, 1.0 - abs(float(r["created_at"]) - trigger_ts) / 600.0)
                if score > best_score:
                    best_score, best = score, r
            if best is None or best_score < 1.0:
                return {"rows": [], "count": 0, "total": 0, "context": True,
                        "error": "未在归档中找到触发消息（可能已被清理或为后台测试）"}
            conv_key = str(best["conv_key"])
            before = c.execute(
                "SELECT id, conv_key, sender_id, sender_name, content, created_at, image_urls FROM room_logs "
                "WHERE conv_key=? AND id<? ORDER BY id DESC LIMIT ?",
                (conv_key, int(best["id"]), span_n),
            ).fetchall()
            after = c.execute(
                "SELECT id, conv_key, sender_id, sender_name, content, created_at, image_urls FROM room_logs "
                "WHERE conv_key=? AND id>? ORDER BY id ASC LIMIT ?",
                (conv_key, int(best["id"]), span_n),
            ).fetchall()
        raw = list(reversed(before)) + [best] + list(after)
        rows: list[dict[str, Any]] = []
        for r in raw:
            plat, kind, cid = parse_conv_key(str(r["conv_key"]))
            sname = str(r["sender_name"] or "")
            image_urls = str(r["image_urls"] or "[]")
            try:
                images = [{"id": token[6:]} if token.startswith("media:") else {"src": token}
                          for token in json.loads(image_urls) if token.startswith(("media:", "https://", "http://"))]
            except Exception:
                images = []
            rows.append({
                "id": int(r["id"]), "platform_key": plat, "kind_key": kind, "chat_id": cid,
                "sender_id": str(r["sender_id"] or ""),
                "sender_username": _decode(sname) or str(r["sender_id"] or ""),
                "is_bot": 1 if sname == "FM" else 0,
                "body_text": _decode(r["content"]),
                "recorded_at": _iso_utc(float(r["created_at"] or 0.0)),
                "image_urls": image_urls, "images": images,
            })
        return {"rows": rows, "count": len(rows), "total": len(rows), "context": True,
                "target_id": int(best["id"])}

    def analytics_messages(self, days: int = 14, chat: str = "") -> dict[str, Any]:
        days_n, since_ts, dates = _day_window(days)
        clauses = ["created_at >= ?"]
        params: list[Any] = [since_ts]
        if not chat:
            clauses.append("NOT (conv_key LIKE 'mx_room_%' AND sender_id LIKE '@qq_%')")
        if chat:
            convs = chat_id_to_convs(chat)
            clauses.append(f"conv_key IN ({','.join('?' for _ in convs)})")
            params.extend(convs)
        where = " WHERE " + " AND ".join(clauses)

        daily_sql = (
            "SELECT date(created_at + 28800, 'unixepoch') AS day, "
            "COUNT(*) AS total, "
            "SUM(CASE WHEN sender_name='FM' THEN 1 ELSE 0 END) AS bot, "
            "SUM(CASE WHEN sender_name!='FM' THEN 1 ELSE 0 END) AS human, "
            "COUNT(DISTINCT CASE WHEN sender_name!='FM' AND sender_id!='' THEN sender_id END) AS active_senders "
            f"FROM room_logs {where} GROUP BY day"
        )
        heat_sql = (
            "SELECT CAST(strftime('%w', created_at + 28800, 'unixepoch') AS INTEGER) AS dow, "
            "CAST(strftime('%H', created_at + 28800, 'unixepoch') AS INTEGER) AS hour, "
            "COUNT(*) AS n, SUM(CASE WHEN sender_name!='FM' THEN 1 ELSE 0 END) AS human "
            f"FROM room_logs {where} GROUP BY dow, hour"
        )
        totals_sql = (
            "SELECT COUNT(*) AS total, SUM(CASE WHEN sender_name='FM' THEN 1 ELSE 0 END) AS bot, "
            "COUNT(DISTINCT CASE WHEN sender_name!='FM' AND sender_id!='' THEN sender_id END) AS active_senders "
            f"FROM room_logs {where}"
        )
        with self.store._conn_ro() as c:
            buckets = {str(r["day"] or ""): dict(r) for r in c.execute(daily_sql, tuple(params)).fetchall()}
            heat_rows = c.execute(heat_sql, tuple(params)).fetchall()
            tot_row = dict(c.execute(totals_sql, tuple(params)).fetchone() or {})

        daily = []
        for d in dates:
            row = buckets.get(d) or {}
            daily.append({
                "date": d,
                "total": int(row.get("total") or 0),
                "bot": int(row.get("bot") or 0),
                "human": int(row.get("human") or 0),
                "active_senders": int(row.get("active_senders") or 0),
                "new_senders": 0,
            })

        grid = [[0 for _ in range(24)] for _ in range(7)]
        human_grid = [[0 for _ in range(24)] for _ in range(7)]
        for r in heat_rows:
            try:
                dow = int(r["dow"] or 0)
                hr = int(r["hour"] or 0)
            except Exception:
                continue
            idx = (dow + 6) % 7
            if 0 <= idx < 7 and 0 <= hr < 24:
                grid[idx][hr] += int(r["n"] or 0)
                human_grid[idx][hr] += int(r["human"] or 0)

        flat_max = max((max(row) for row in grid), default=0)
        peak = {"weekday": "", "hour": 0, "count": 0, "label": ""}
        for i, row in enumerate(grid):
            for h, cnt in enumerate(row):
                if cnt > peak["count"]:
                    peak = {"weekday": WEEKDAYS[i], "hour": h, "label": f"{WEEKDAYS[i]} {h:02d}:00", "count": cnt}

        tot_msgs = int(tot_row.get("total") or 0)
        tot_bot = int(tot_row.get("bot") or 0)
        busiest = max(daily, key=lambda x: x["total"], default={"date": "", "total": 0})
        return {
            "days": days_n,
            "from": dates[0] if dates else "",
            "to": dates[-1] if dates else "",
            "daily": daily,
            "totals": {
                "messages": tot_msgs,
                "bot": tot_bot,
                "human": max(0, tot_msgs - tot_bot),
                "active_senders": int(tot_row.get("active_senders") or 0),
                "new_senders": 0,
                "days": days_n,
                "avg_per_day": round(tot_msgs / max(1, len(daily)), 1),
                "avg_human_per_day": round(max(0, tot_msgs - tot_bot) / max(1, len(daily)), 1),
                "bot_ratio": round(tot_bot / max(1, tot_msgs), 3),
                "busiest_day": {"date": busiest.get("date", ""), "total": busiest.get("total", 0)},
                "peak_hour": peak,
                "active_hours": sum(1 for row in grid for cnt in row if cnt > 0),
            },
            "heatmap": {
                "weekdays": list(WEEKDAYS),
                "hours": list(range(24)),
                "grid": grid,
                "human_grid": human_grid,
                "max": flat_max,
                "total": sum(sum(row) for row in grid),
                "peak": peak,
            },
            "source": "fmbot:room_logs",
        }

    def analytics_latency(self, days: int = 7) -> dict[str, Any]:
        days_n, since_ts, _ = _day_window(days)
        with self.store._conn_ro() as c:
            rows = c.execute(
                "SELECT id, source, provider, duration_ms, created_at FROM traces WHERE created_at >= ? ORDER BY created_at DESC LIMIT 2000",
                (since_ts,),
            ).fetchall()
        vals = sorted(float(r["duration_ms"] or 0) for r in rows if float(r["duration_ms"] or 0) > 0)
        buckets = [
            ("0-0.5s", 0, 500), ("0.5-1s", 500, 1000), ("1-2s", 1000, 2000),
            ("2-5s", 2000, 5000), ("5-10s", 5000, 10000), ("10-20s", 10000, 20000),
            ("20-30s", 20000, 30000), ("30-60s", 30000, 60000), ("60s+", 60000, None),
        ]
        histogram = []
        for label, lo, hi in buckets:
            cnt = sum(1 for v in vals if v >= lo and (hi is None or v < hi))
            histogram.append({"bucket": label, "low_ms": lo, "high_ms": hi, "count": cnt, "ratio": round(cnt / max(1, len(vals)), 3)})

        daily: dict[str, list[float]] = {}
        recent = []
        for idx, r in enumerate(rows):
            ms = float(r["duration_ms"] or 0)
            ts = float(r["created_at"] or 0)
            if ms > 0 and ts > 0:
                dstr = datetime.fromtimestamp(ts, tz=TZ_LOCAL).strftime("%Y-%m-%d")
                daily.setdefault(dstr, []).append(ms)
            if idx < 15:
                recent.append({
                    "run_id": str(r["id"]),
                    "source": str(r["source"] or ""),
                    "provider": str(r["provider"] or ""),
                    "ms": round(ms, 1),
                    "at": _iso_utc(ts),
                })

        daily_rows = []
        for d in sorted(daily.keys()):
            dv = sorted(daily[d])
            daily_rows.append({
                "date": d,
                "runs": len(dv),
                "avg_ms": round(sum(dv) / len(dv), 1),
                "p90_ms": round(_percentile(dv, 90), 1),
            })

        return {
            "days": days_n,
            "count": len(vals),
            "ms": {
                "p50": round(_percentile(vals, 50), 1),
                "p90": round(_percentile(vals, 90), 1),
                "p95": round(_percentile(vals, 95), 1),
                "avg": round(sum(vals) / len(vals), 1) if vals else 0.0,
                "max": round(vals[-1], 1) if vals else 0.0,
            },
            "histogram": histogram,
            "daily": daily_rows,
            "recent": recent,
            "source": "fmbot:traces",
        }

    def groups_counts(self) -> dict[str, Any]:
        with self.store._conn_ro() as c:
            rows = c.execute(
                "SELECT conv_key, COUNT(*) AS n, MAX(created_at) AS last_ts, "
                "MAX(CASE WHEN sender_name!='FM' AND sender_name!='' THEN sender_name ELSE '' END) AS peer_name, "
                "(SELECT content FROM room_logs r2 WHERE r2.conv_key=room_logs.conv_key ORDER BY r2.created_at DESC, r2.id DESC LIMIT 1) AS last_text, "
                "(SELECT sender_name FROM room_logs r3 WHERE r3.conv_key=room_logs.conv_key ORDER BY r3.created_at DESC, r3.id DESC LIMIT 1) AS last_sender "
                "FROM room_logs GROUP BY conv_key"
            ).fetchall()
        counts: dict[str, int] = {}
        chat_groups: list[str] = []
        private_stats: dict[str, dict[str, Any]] = {}
        chats: list[dict[str, Any]] = []
        for r in rows:
            ck = str(r["conv_key"] or "")
            plat, kind, cid = parse_conv_key(ck)
            n = int(r["n"] or 0)
            if not cid:
                continue
            counts[cid] = counts.get(cid, 0) + n
            if kind == "ChatGroup":
                if cid not in chat_groups:
                    chat_groups.append(cid)
            else:
                private_stats[cid] = {"platform": plat, "messages": n}
            chats.append({
                "chat_id": cid,
                "kind_key": kind,
                "platform_key": plat,
                "count": n,
                "last_at": _iso_utc(float(r["last_ts"] or 0)),
                "peer_name": _decode(r["peer_name"]),
                "preview": _decode(r["last_text"])[:120] if "last_text" in r.keys() else "",
                "preview_sender": _decode(r["last_sender"]) if "last_sender" in r.keys() else "",
            })
        # Registered groups (joined via invite / group_increase) must show in
        # the backend even before the first archived message.
        group_names: dict[str, str] = {}
        try:
            with self.store._conn_ro() as c:
                reg_rows = c.execute(
                    "SELECT key, value FROM kv_state WHERE key LIKE 'group_registry:%'"
                ).fetchall()
            for r in reg_rows:
                try:
                    rec = json.loads(str(r["value"] or "{}"))
                except Exception:
                    rec = {}
                gid = str(rec.get("group_id") or str(r["key"]).split(":", 1)[-1])
                if not gid:
                    continue
                if rec.get("name"):
                    group_names[gid] = str(rec["name"])
                if gid not in chat_groups:
                    chat_groups.append(gid)
                    counts.setdefault(gid, 0)
                    chats.append({
                        "chat_id": gid,
                        "kind_key": "ChatGroup",
                        "platform_key": "PlatformQQ",
                        "count": 0,
                        "last_at": _iso_utc(float(rec.get("registered_at") or 0)),
                        "peer_name": str(rec.get("name") or ""),
                    })
        except Exception:
            pass
        friend_names: dict[str, str] = {}
        try:
            with self.store._conn_ro() as c:
                for r in c.execute("SELECT key, value FROM kv_state WHERE key LIKE 'friend_registry:%'"):
                    try:
                        rec = json.loads(str(r["value"] or "{}"))
                    except Exception:
                        rec = {}
                    uid = str(rec.get("user_id") or str(r["key"]).split(":", 1)[-1])
                    nm = str(rec.get("remark") or rec.get("nickname") or "")
                    if uid and nm:
                        friend_names[uid] = nm
        except Exception:
            pass
        chats.sort(key=lambda x: x["last_at"], reverse=True)
        return {"counts": counts, "chat_groups": chat_groups, "private_stats": private_stats,
                "chats": chats[:200], "group_names": group_names, "friend_names": friend_names}

    def group_detail(self, group_id: str) -> dict[str, Any]:
        convs = chat_id_to_convs(group_id)
        where = f"WHERE conv_key IN ({','.join('?' for _ in convs)})"
        with self.store._conn_ro() as c:
            total = int(c.execute(f"SELECT COUNT(*) FROM room_logs {where}", tuple(convs)).fetchone()[0])
            recent_raw = c.execute(
                f"SELECT sender_name, content, created_at FROM room_logs {where} ORDER BY created_at DESC, id DESC LIMIT 30",
                tuple(convs),
            ).fetchall()
            top_raw = c.execute(
                f"SELECT sender_name, COUNT(*) AS n FROM room_logs {where} AND sender_name!='FM' GROUP BY sender_name ORDER BY n DESC LIMIT 8",
                tuple(convs),
            ).fetchall()
        return {
            "messages": total,
            "recent": [
                {
                    "sender_username": str(r["sender_name"] or ""),
                    "body_text": _decode(r["content"]),
                    "is_bot": 1 if str(r["sender_name"] or "") == "FM" else 0,
                    "recorded_at": _iso_utc(float(r["created_at"] or 0)),
                }
                for r in recent_raw
            ],
            "top_senders": [{"sender_username": str(r["sender_name"] or ""), "n": int(r["n"] or 0)} for r in top_raw],
        }

    def analytics_groups(self, days: int = 30, limit: int = 15) -> dict[str, Any]:
        days_n, since_ts, _ = _day_window(days)
        lim = max(1, min(50, int(limit or 15)))
        with self.store._conn_ro() as c:
            rows = c.execute(
                "SELECT conv_key, COUNT(*) AS total, SUM(CASE WHEN sender_name='FM' THEN 1 ELSE 0 END) AS bot, "
                "COUNT(DISTINCT CASE WHEN sender_name!='FM' AND sender_id!='' THEN sender_id END) AS senders, MAX(created_at) AS last_ts "
                "FROM room_logs WHERE created_at >= ? GROUP BY conv_key ORDER BY total DESC LIMIT ?",
                (since_ts, lim),
            ).fetchall()
        items = []
        for r in rows:
            plat, kind, cid = parse_conv_key(str(r["conv_key"]))
            tot = int(r["total"] or 0)
            bot = int(r["bot"] or 0)
            items.append({
                "chat_id": cid,
                "platform_key": plat,
                "kind_key": kind,
                "total": tot,
                "bot": bot,
                "human": max(0, tot - bot),
                "senders": int(r["senders"] or 0),
                "last_at": _iso_utc(float(r["last_ts"] or 0))[:19],
            })
        return {"days": days_n, "items": items}

    def tools_stats_and_audit(self, days: int = 7, tool: str = "", status: str = "", limit: int = 200) -> dict[str, Any]:
        days_n, since_ts, dates = _day_window(days)
        lim = max(1, min(1000, int(limit or 200)))
        with self.store._conn_ro() as c:
            rows = c.execute(
                "SELECT steps_json, created_at FROM traces WHERE created_at >= ? ORDER BY created_at DESC LIMIT 2000",
                (since_ts,),
            ).fetchall()
        audit_rows: list[dict[str, Any]] = []
        stats: dict[str, dict[str, Any]] = {}
        daily_calls: dict[str, dict[str, int]] = {}
        for r in rows:
            at_iso = _iso_utc(float(r["created_at"] or 0))[:19]
            d_local = datetime.fromtimestamp(float(r["created_at"] or 0), tz=TZ_LOCAL).strftime("%Y-%m-%d")
            try:
                steps = json.loads(str(r["steps_json"] or "[]"))
            except Exception:
                steps = []
            for st in steps:
                if not isinstance(st, dict):
                    continue
                tname = str(st.get("tool") or "").strip()
                if not tname:
                    continue
                ok = bool(st.get("ok", True))
                st_str = "ok" if ok else "error"
                entry = stats.setdefault(tname, {"tool": tname, "calls": 0, "failures": 0, "last": ""})
                entry["calls"] += 1
                if not ok:
                    entry["failures"] += 1
                if at_iso > entry["last"]:
                    entry["last"] = at_iso
                dc = daily_calls.setdefault(d_local, {"calls": 0, "failures": 0})
                dc["calls"] += 1
                if not ok:
                    dc["failures"] += 1
                if (not tool or tool in tname) and (not status or status == st_str):
                    if len(audit_rows) < lim:
                        audit_rows.append({
                            "at": at_iso,
                            "tool": tname,
                            "status": st_str,
                            "result": str(st.get("preview") or "")[:400],
                        })
        stats_rows = sorted(stats.values(), key=lambda x: -x["calls"])
        charts = [{"date": d, "calls": daily_calls.get(d, {}).get("calls", 0), "failures": daily_calls.get(d, {}).get("failures", 0)} for d in dates]
        return {
            "days": days_n,
            "audit_rows": audit_rows,
            "stats_rows": stats_rows,
            "total_calls": sum(x["calls"] for x in stats_rows),
            "charts": charts,
        }

    def search_members(self, q: str = "", limit: int = 500) -> dict[str, Any]:
        query = (q or "").strip()
        lim = max(1, min(1000, int(limit or 500)))
        with self.store._conn_ro() as c:
            if query:
                rows = c.execute(
                    "SELECT sender_id, sender_name, created_at FROM room_logs "
                    "WHERE sender_name!='FM' AND sender_id!='' AND (sender_name LIKE ? OR sender_id = ?) "
                    "ORDER BY created_at DESC LIMIT 2000",
                    (f"%{query}%", query),
                ).fetchall()
                ids: list[str] = []
                for r in rows:
                    sid = str(r["sender_id"] or "")
                    if sid and sid not in ids:
                        ids.append(sid)
                        if len(ids) >= 8:
                            break
                matches = []
                for sid in ids:
                    cnt, last_ts = c.execute(
                        "SELECT COUNT(*), MAX(created_at) FROM room_logs WHERE sender_id=?",
                        (sid,),
                    ).fetchone()
                    names = c.execute(
                        "SELECT DISTINCT sender_name FROM room_logs WHERE sender_id=? AND sender_name!='' LIMIT 10",
                        (sid,),
                    ).fetchall()
                    matches.append({
                        "user_id": sid,
                        "aliases": [str(x[0]) for x in names],
                        "messages": int(cnt or 0),
                        "last_seen": _iso_utc(float(last_ts or 0))[:19],
                    })
                return {"matches": matches}

            since_30d = time.time() - 30 * 86400
            top = c.execute(
                "SELECT sender_id, MAX(sender_name) AS name, COUNT(*) AS cnt, MAX(created_at) AS last_ts "
                "FROM room_logs WHERE created_at >= ? AND sender_name!='FM' AND sender_id!='' "
                "GROUP BY sender_id ORDER BY cnt DESC LIMIT ?",
                (since_30d, lim),
            ).fetchall()
            items = [
                {
                    "sender_id": str(r["sender_id"]),
                    "name": str(r["name"] or r["sender_id"]),
                    "messages": int(r["cnt"] or 0),
                    "last_seen": _iso_utc(float(r["last_ts"] or 0))[:19],
                }
                for r in top
            ]
            return {"items": items, "count": len(items)}
