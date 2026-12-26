"""群日报插件：23:59 自动提炼当日 Top 活跃群 AI 话题存档，00:00-00:30 补跑。

生成逻辑全在插件里（选群/精选片段/抽样/prompt/解析/主备模型切换/存档编排）；
归档读取、模型调用、存档与自动账本由核心经
ctx.services["digest_gateway"](action, params, timeout_s) 注入，
账号与密钥留在宿主，插件包不带群号/QQ/密钥。不发群消息。
定时由核心调度器每分钟调 on_schedule()；手动重新提炼走 generate()/handle()。
"""
from __future__ import annotations

import asyncio
import json
import threading
from datetime import datetime, timedelta, timezone

try:
    from fmbot.plugin_api import RouteResult
except ImportError:
    class RouteResult:  # noqa: D101
        def __init__(self, action="pass", payload=None):
            self.action = action
            self.payload = payload


def extract_json_block(raw_text: str) -> dict:
    txt = str(raw_text or "").strip()
    if "```" in txt:
        for part in txt.split("```"):
            p = part.strip()
            if p.startswith("json"):
                p = p[4:].strip()
            if p.startswith("{"):
                txt = p
                break
    start = txt.find("{")
    end = txt.rfind("}")
    if start >= 0 and end > start:
        return json.loads(txt[start:end + 1])
    return json.loads(txt)


def parse_digest(content: str) -> dict:
    parsed = extract_json_block(content)
    return {
        "summary": str(parsed.get("summary") or "").strip()[:400],
        "topics": [str(x).strip()[:60] for x in (parsed.get("topics") or []) if str(x).strip()][:6],
        "pending": [str(x).strip()[:80] for x in (parsed.get("pending") or []) if str(x).strip()][:4],
    }


def select_lines(rows, tz, min_lines=5):
    """精选片段：过滤长赛文、单条截 130 字、>100 条抽样保尾 50。返回 (lines, char_count)。"""
    lines: list[str] = []
    char_count = 0
    for r in sorted(rows or [], key=lambda x: float(x.get("occurred_at") or 0.0)):
        txt = str(r.get("text") or "").strip()
        if not txt:
            continue
        if ("赛文" in txt or "跟打器" in txt) and len(txt) > 180:
            continue
        try:
            hm = datetime.fromtimestamp(float(r.get("occurred_at") or 0.0), tz).strftime("%H:%M")
        except Exception:
            hm = ""
        sn = str(r.get("sender_name") or r.get("sender_id") or "群友")
        clean = " ".join(txt.splitlines())[:130]
        lines.append(f"[{hm}] {sn}: {clean}")
        char_count += len(clean)
    if len(lines) > 100:
        step = max(1, (len(lines) - 50) // 50)
        lines = lines[:-50:step][:50] + lines[-50:]
    return lines, char_count


def build_prompt(chat_label: str, group_name: str, date_text: str, msg_lines) -> str:
    return (
        f"请阅读 {chat_label}「{group_name}」在 {date_text} 的群聊精选片段，提炼真正有信息量的群日报摘要。\n"
        "要求：\n"
        "1. 严格输出 JSON 对象，包含 3 个字段：summary（2~3句干练自然人话，概括今天核心讨论、技术折腾、有趣梗或赛文战果，禁止空话套话）、"
        "topics（3~5条短标签+要点数组，每条18字以内）、pending（0~3条当日未决问题或待办数组，没有就给空数组[]）。\n"
        "2. 禁止编造群里没提到的用户名或事件。\n\n"
        "群聊记录如下：\n" + "\n".join(msg_lines)
    )


class GroupDailyPlugin:
    def __init__(self, ctx):
        self.ctx = ctx
        cfg = dict(getattr(ctx, "config", None) or {})
        self.chat_label = str(cfg.get("chat_label") or "QQ 群")
        self.tz = timezone(timedelta(hours=float(cfg.get("timezone_offset_hours", 8))))
        self.auto_hour = int(cfg.get("auto_hour", 23))
        self.auto_minute = int(cfg.get("auto_minute", 59))
        self.catchup_end_minute = int(cfg.get("catchup_end_minute", 30))
        self.top_groups = int(cfg.get("top_groups", 3))
        self.min_lines = int(cfg.get("min_lines", 5))
        self._lock = threading.Lock()

    # ── 宿主能力 ──────────────────────────────────────────────
    def _gateway(self):
        gw = (getattr(self.ctx, "services", None) or {}).get("digest_gateway")
        if gw is None:
            raise RuntimeError("digest_gateway not injected")
        return gw

    def _call(self, action, params, timeout_s=30.0):
        res = self._gateway()(action, params or {}, float(timeout_s))
        if not isinstance(res, dict):
            raise RuntimeError(f"digest_gateway {action} bad response")
        if res.get("ok") is False:
            raise RuntimeError(str(res.get("error") or f"digest_gateway {action} failed"))
        return res

    def _log(self, msg):
        log = getattr(self.ctx, "log", None)
        if log:
            log(msg)

    # ── 生成（自动与手动同一条路径） ──────────────────────────
    def _summarize(self, group_name, date_text, lines):
        prompt = build_prompt(self.chat_label, group_name, date_text, lines)
        try:
            res = self._call("model", {"prompt": prompt, "stage": "primary"}, timeout_s=60.0)
            parsed = parse_digest(str(res.get("content") or ""))
            if parsed.get("summary"):
                self._log(f"digest via primary model {res.get('model') or ''}".strip())
                return parsed, str(res.get("model") or "")
            self._log("digest primary empty summary, fallback")
        except Exception as exc:
            self._log(f"digest primary failed ({type(exc).__name__}: {exc}), fallback")
        res = self._call("model", {"prompt": prompt, "stage": "fallback"}, timeout_s=60.0)
        return parse_digest(str(res.get("content") or "")), str(res.get("model") or "")

    def generate(self, payload=None) -> dict:
        payload = payload or {}
        group_raw = str(payload.get("group_id") or "").strip()
        date_req = str(payload.get("date") or "").strip()
        force = bool(payload.get("force", False))
        with self._lock:
            data = self._call("day_groups", {"date": date_req, "group_id": group_raw},
                              timeout_s=60.0)
            date_text = str(data.get("date") or date_req)
            groups = [g for g in (data.get("groups") or []) if isinstance(g, dict)]
            resolved = str(data.get("group_id") or "").strip()
            if resolved:
                targets = [g for g in groups if str(g.get("group_id") or "") == resolved][:1]
            else:
                targets = sorted(groups, key=lambda g: -len(g.get("rows") or []))[:self.top_groups]
            generated: list[dict] = []
            for g in targets:
                gid = str(g.get("group_id") or "").strip()
                rows = g.get("rows") or []
                existing = g.get("existing")
                if existing and not force:
                    generated.append(existing)
                    continue
                lines, char_count = select_lines(rows, self.tz, self.min_lines)
                if len(lines) < self.min_lines:
                    continue
                gname = str(g.get("group_name") or gid)
                res, model_used = self._summarize(gname, date_text, lines)
                if not res.get("summary"):
                    continue
                saved = self._call("save", {
                    "date": date_text, "group_id": gid, "group_name": gname,
                    "summary": res["summary"], "topics": res["topics"],
                    "pending": res["pending"], "msg_count": len(rows),
                    "char_count": char_count, "model": model_used,
                }, timeout_s=30.0)
                digest = saved.get("digest")
                if isinstance(digest, dict) and digest:
                    generated.append(digest)
            return {"ok": True, "date": date_text, "count": len(generated),
                    "digests": generated}

    # ── 定时：23:59 当日 + 00:00-00:30 补跑昨日，账本防重 ─────
    def auto_target(self, now=None):
        now = now or datetime.now(self.tz)
        if (now.hour, now.minute) >= (self.auto_hour, self.auto_minute):
            return now.strftime("%Y-%m-%d")
        if now.hour == 0 and now.minute <= self.catchup_end_minute:
            return (now - timedelta(days=1)).strftime("%Y-%m-%d")
        return None

    def run_auto_once(self, now=None) -> dict:
        now = now or datetime.now(self.tz)
        target = self.auto_target(now)
        if not target:
            return {"ok": True, "skipped": "outside_window"}
        state = self._call("auto_state", {}, timeout_s=10.0)
        if str(state.get("date") or "") == target:
            return {"ok": True, "skipped": "already_done", "date": target}
        data = self.generate({"date": target})
        if not (isinstance(data, dict) and data.get("ok") is False):
            self._call("auto_mark", {"date": target, "at": now.isoformat()}, timeout_s=10.0)
            self._log(f"digest-auto generated {target}")
        return {"ok": True, "date": target, "count": data.get("count", 0)}

    async def on_schedule(self):
        if (getattr(self.ctx, "services", None) or {}).get("digest_gateway") is None:
            import time as _time
            last = getattr(self, "_gw_missing_logged_at", 0.0)
            if _time.time() - last >= 3600:
                self._gw_missing_logged_at = _time.time()
                self._log("digest-auto digest_gateway not injected, skipping (logged hourly)")
            return
        try:
            res = await asyncio.to_thread(self.run_auto_once)
            if isinstance(res, dict) and not res.get("skipped"):
                self._log(f"digest-auto done date={res.get('date')} count={res.get('count')}")
        except Exception as exc:
            self._log(f"digest-auto {type(exc).__name__}: {exc}")

    # ── 宿主对外操作 ──────────────────────────────────────────
    def status(self) -> dict:
        state = {}
        try:
            state = self._call("auto_state", {}, timeout_s=10.0)
        except Exception as exc:
            state = {"error": str(exc)}
        return {"ok": True, "plugin": "group-daily",
                "auto_state": {"date": state.get("date") or "", "at": state.get("at") or ""},
                "config": {"auto": f"{self.auto_hour:02d}:{self.auto_minute:02d}",
                           "catchup_end_minute": self.catchup_end_minute,
                           "top_groups": self.top_groups}}

    def handle(self, action, params=None) -> dict:
        params = params or {}
        if action == "generate":
            return self.generate(params)
        if action == "status":
            return self.status()
        raise ValueError(f"unknown group-daily action {action}")

    def route(self, event, stage="late"):
        return RouteResult("pass", None)

    async def execute(self, event, payload):
        return False


def setup(ctx):
    return GroupDailyPlugin(ctx)
