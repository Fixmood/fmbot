"""QQ 空间说说 + 互动插件。

自主营业：每天四个生活时段（早起/午饭/傍晚/睡前）各随机挑一个时间点发一条
带配图说说。硬上限每天 4 条、每时段 1 条；发送前查真实列表同主题防重；
尝试账本落盘，结果不确定（可能已发出但回执异常）锁定时段当天不再重试，
只有登录失效才冷却后重试，宁可少发不重复。

互动：每 10 分钟轮询最近说说的评论/点赞计数增量（网关读不到明细时走
计数模式），有人互动就在自己说说下回一句；每天最多 10 条、每条说说
最多 3 条，7 天前的旧说说不互动，首跑只建基线，写前记账防重复。

核心能力全部由宿主注入（ctx.services），插件不带账号/cookie/密钥：
- qzone_gateway(action, params, timeout_s) -> dict
    网关动作：send_qzone_msg / get_qzone_msg_list / get_qzone_feeds /
    get_qzone_msg_detail / comment_qzone / like_qzone / unlike_qzone /
    delete_qzone_msg / get_login_info。send 不得盲重试（非幂等）。
- copy_chat(prompt, timeout_s=45, agy=False) -> str
    文案模型；agy=True 时走宿主备用链。失败抛异常。
- draw_image(prompt, persona=False) -> (error_text, image_url)
    生图；persona=True 时宿主带人物参考图并包身份提示词。
- resolve_image(ref) -> (bytes|None, ext)
- life_context() -> {"world": {...}, "bili_titles": [str]}
    世界快照（城市/路/餐食/附近）与最近刷到的视频标题，可空。

数据（config/history/attempts/interact_state/daily_outfit/imgs）存
ctx.data_dir；宿主可把 data_dir 指到既有目录实现无损迁移。
没注入 gateway 时插件只加载不干活（on_schedule 直接返回）。
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import re
import threading
import time
from pathlib import Path

ROUTINE_SLOTS = [
    ("morning", 7 * 60 + 35, 9 * 60 + 40, "早起 / 吃早点", "☀️"),
    ("noon", 11 * 60 + 40, 15 * 60 + 20, "午饭 / 好玩的地方", "🍱"),
    ("dinner", 16 * 60 + 50, 19 * 60 + 30, "下午 / 傍晚吃饭", "🍜"),
    ("sleep", 22 * 60 + 15, 23 * 60 + 45, "晚上睡觉前", "🌙"),
]

DEFAULT_CONFIG = {
    "auto_enabled": True,
    "interact_enabled": True,
    "schedule_mode": "routine",
    "daily_limit": 4,
    "cooldown_sec": 1800,
    "active_start_hour": 9,
    "active_end_hour": 23,
    "with_selfie": True,
    "ugc_right": 1,
    "today_date": "",
    "today_count": 0,
    "routine_date": "",
    "routine_plan": {},
    "last_post_at": 0.0,
    "last_attempt_at": 0.0,
    "last_error": "",
    "last_tid": "",
}

AUTO_DAILY_HARD_LIMIT = 4
INTERACT_POLL_SEC = 1800
INTERACT_MAX_DETAIL_PER_POLL = 3
INTERACT_DETAIL_AGE_SEC = 3 * 86400
INTERACT_MAX_REPLY_DAY = 10
INTERACT_MAX_REPLY_PERSON_DAY = 3
INTERACT_MAX_LIKEBACK_DAY = 10
INTERACT_POST_AGE_SEC = 7 * 86400
_LOGIN_MARKERS = ("-3000", "need login", "请先登录", "请先登陆")


class _RouteResult:
    def __init__(self, action="pass", payload=None):
        self.action = action
        self.payload = payload


def setup(ctx):
    return QZonePlugin(ctx)


class QZonePlugin:
    def __init__(self, ctx):
        self.ctx = ctx
        self.config = ctx.config or {}
        self.data_dir = Path(ctx.data_dir)
        self.cfg_file = self.data_dir / "config.json"
        self.hist_file = self.data_dir / "history.json"
        self.img_dir = self.data_dir / "imgs"
        self.attempts_file = self.data_dir / "attempts.json"
        self.interact_file = self.data_dir / "interact_state.json"
        self.outfit_file = self.data_dir / "daily_outfit.json"
        services = getattr(ctx, "services", None) or {}
        self._gateway_fn = services.get("qzone_gateway")
        self._copy_chat_fn = services.get("copy_chat")
        self._draw_fn = services.get("draw_image")
        self._resolve_fn = services.get("resolve_image")
        self._life_fn = services.get("life_context")
        self._lock = threading.Lock()
        self._auto_lock = threading.Lock()
        self._publish_lock = threading.Lock()
        self._interact_lock = threading.Lock()
        self._outfit_lock = threading.Lock()
        self._pose_lock = threading.Lock()
        self._pose_history: dict = {}
        # Publish guard: a dead QZone login used to be retried 11x in the
        # same second by upstream callers. Login failures cool down for
        # 5 minutes without touching the gateway, identical successful
        # posts dedupe for 2 minutes.
        self._publish_guard = {"login_fail_until": 0.0, "last_ok_key": "",
                               "last_ok_at": 0.0, "last_ok_result": None}
        self._last_auto_check = 0.0

    # ── 宿主能力 ──────────────────────────────────────────────────
    def _gateway(self, action, params, timeout_s=22.0):
        if self._gateway_fn is None:
            return {"status": "failed", "message": "qzone gateway not injected"}
        return self._gateway_fn(action, params, timeout_s) or {}

    def _copy_chat(self, prompt, timeout_s=45.0, agy=False):
        if self._copy_chat_fn is None:
            raise RuntimeError("copy_chat not injected")
        return self._copy_chat_fn(prompt, timeout_s=timeout_s, agy=agy)

    def _draw(self, prompt, persona=False):
        if self._draw_fn is None:
            return "draw_image not injected", ""
        err, url = self._draw_fn(prompt, persona=persona)
        return err or "", url or ""

    def _resolve_image(self, ref):
        if self._resolve_fn is not None:
            return self._resolve_fn(ref)
        u = (ref or "").strip()
        if u.startswith(("http://", "https://")):
            import urllib.request
            with urllib.request.urlopen(
                    urllib.request.Request(u, headers={"User-Agent": "fm-qzone-plugin/1.0"}),
                    timeout=25.0) as resp:
                b = resp.read()
            if len(b) > 400:
                return b, ("jpg" if b[:3] == b"\xff\xd8\xff" else
                           ("png" if b[:4] == b"\x89PNG" else "jpg"))
        if u and Path(u).is_file():
            b = Path(u).read_bytes()
            return b, ("jpg" if b[:3] == b"\xff\xd8\xff" else
                       ("png" if b[:4] == b"\x89PNG" else "jpg"))
        return None, ""

    def _life(self):
        if self._life_fn is None:
            return {}
        try:
            return self._life_fn() or {}
        except Exception:
            return {}

    def _world(self):
        w = self._life().get("world")
        return w if isinstance(w, dict) else {}

    @property
    def _persona(self):
        return str(self.config.get("persona_label") or "一个20岁左右女生")

    # ── 插件接口 ──────────────────────────────────────────────────
    def route(self, event, stage="late"):
        return _RouteResult("pass")

    async def execute(self, event, payload):
        return False

    async def on_schedule(self):
        """核心每分钟调一次：自动说说到点检查 + 互动满 10 分钟轮询。"""
        if self._gateway_fn is None:
            return
        await asyncio.to_thread(self._schedule_tick)

    def _schedule_tick(self):
        now = time.time()
        try:
            self.run_qzone_auto_once(force=False)
        except Exception as exc:
            print(f"[qzone-auto] loop error: {exc}", flush=True)
        try:
            st = self._load_qzone_interact_state()
            if now - float(st.get("last_poll_at") or 0) >= INTERACT_POLL_SEC:
                self.run_qzone_interact_once()
        except Exception as exc:
            print(f"[qzone-interact] loop error: {exc}", flush=True)

    # ── 对外操作（宿主 HTTP/工具层调） ────────────────────────────
    def publish(self, **kwargs):
        return self._exec_qzone_publish(**kwargs)

    def read(self, target_uin="", mode="msg_list", limit=8):
        return self._exec_qzone_read(target_uin, mode=mode, limit=limit)

    def interact_action(self, action, tid, target_uin="", content=""):
        return self._exec_qzone_interact(action, tid, target_uin, content)

    def auto_once(self, force=False, ugc_right_override=None):
        return self.run_qzone_auto_once(force=force, ugc_right_override=ugc_right_override)

    def interact_once(self):
        return self.run_qzone_interact_once()

    def status(self):
        cfg = self._load_qzone_config()
        st = self._load_qzone_interact_state()
        return {"ok": True, "config": cfg, "history": self._load_qzone_history()[:30],
                "interact": {"baseline_done": bool(st.get("baseline_done")),
                             "last_poll_at": st.get("last_poll_at"),
                             "last_stats": st.get("last_stats"),
                             "last_error": st.get("last_error", ""),
                             "reply_day": st.get("reply_day", 0),
                             "likeback_day": st.get("likeback_day", 0),
                             "fail_until": st.get("fail_until", 0)}}

    def _bj_today_str(self, ts: float | None = None) -> str:
        tm = time.gmtime((ts if ts is not None else time.time()) + 8 * 3600)
        return f"{tm.tm_year:04d}-{tm.tm_mon:02d}-{tm.tm_mday:02d}"

    def _bj_time_str(self, ts: float | None = None) -> str:
        tm = time.gmtime((ts if ts is not None else time.time()) + 8 * 3600)
        return f"{tm.tm_year:04d}-{tm.tm_mon:02d}-{tm.tm_mday:02d} {tm.tm_hour:02d}:{tm.tm_min:02d}:{tm.tm_sec:02d}"

    def _fmt_hhmm(self, minutes: int) -> str:
        m = max(0, min(24 * 60 - 1, int(minutes)))
        return f"{m // 60:02d}:{m % 60:02d}"

    def _build_routine_plan(self, now_ts: float | None = None) -> dict:
        import random
        ts = now_ts if now_ts is not None else time.time()
        tm = time.gmtime(ts + 8 * 3600)
        hhmm = tm.tm_hour * 60 + tm.tm_min
        plan: dict = {}
        for sid, sm, em, _lbl, _ico in ROUTINE_SLOTS:
            if hhmm > em:
                # Window already passed when initializing mid-day
                t_min = random.randint(sm, em)
                plan[sid] = {"target_min": t_min, "done": False, "done_at": "", "skipped_init": True}
            elif hhmm >= sm:
                # Currently inside window: schedule randomly in remaining minutes (minimum +8m to avoid burst)
                lo = min(em, hhmm + 8)
                t_min = random.randint(lo, em) if lo <= em else em
                plan[sid] = {"target_min": t_min, "done": False, "done_at": ""}
            else:
                t_min = random.randint(sm, em)
                plan[sid] = {"target_min": t_min, "done": False, "done_at": ""}
        return plan

    def _attach_routine_slots(self, cfg: dict, now_ts: float | None = None) -> dict:
        ts = now_ts if now_ts is not None else time.time()
        tm = time.gmtime(ts + 8 * 3600)
        hhmm = tm.tm_hour * 60 + tm.tm_min
        plan = cfg.get("routine_plan") if isinstance(cfg.get("routine_plan"), dict) else {}
        slots_out = []
        for sid, sm, em, lbl, ico in ROUTINE_SLOTS:
            item = plan.get(sid) if isinstance(plan.get(sid), dict) else {}
            t_min = int(item.get("target_min") or sm)
            done = bool(item.get("done"))
            done_at = str(item.get("done_at") or "")
            if done:
                status = "done"
            elif hhmm > em or item.get("skipped_init"):
                status = "passed"
            elif sm <= hhmm <= em:
                status = "active"
            else:
                status = "upcoming"
            slots_out.append({
                "id": sid,
                "icon": ico,
                "label": lbl,
                "window": f"{self._fmt_hhmm(sm)}-{self._fmt_hhmm(em)}",
                "target_time": self._fmt_hhmm(t_min),
                "done": done,
                "done_at": done_at,
                "status": status,
            })
        cfg["routine_slots"] = slots_out
        return cfg

    def _ensure_routine_fresh(self, cfg: dict, now_ts: float | None = None) -> bool:
        today = self._bj_today_str(now_ts)
        changed = False
        if str(cfg.get("routine_date") or "") != today or not isinstance(cfg.get("routine_plan"), dict):
            cfg["routine_date"] = today
            cfg["routine_plan"] = self._build_routine_plan(now_ts)
            changed = True
        else:
            for sid, sm, em, _lbl, _ico in ROUTINE_SLOTS:
                if sid not in cfg["routine_plan"]:
                    cfg["routine_plan"][sid] = {"target_min": __import__("random").randint(sm, em), "done": False, "done_at": ""}
                    changed = True
        return changed

    def _load_qzone_config(self) -> dict:
        with self._lock:
            cfg = dict(DEFAULT_CONFIG)
            try:
                if self.cfg_file.is_file():
                    raw = json.loads(self.cfg_file.read_text(encoding="utf-8", errors="ignore"))
                    if isinstance(raw, dict):
                        cfg.update(raw)
            except Exception:
                pass
            today = self._bj_today_str()
            changed = False
            if str(cfg.get("today_date") or "") != today:
                cfg["today_date"] = today
                cfg["today_count"] = 0
                changed = True
            if str(cfg.get("schedule_mode") or "routine") != "routine":
                cfg["schedule_mode"] = "routine"
                changed = True
            try:
                _lim = int(cfg.get("daily_limit") or 0)
            except Exception:
                _lim = 0
            if _lim != 4:
                cfg["daily_limit"] = 4
                changed = True
            if self._ensure_routine_fresh(cfg):
                changed = True
            if changed:
                try:
                    self.data_dir.mkdir(parents=True, exist_ok=True)
                    to_save = {k: cfg[k] for k in DEFAULT_CONFIG if k in cfg}
                    self.cfg_file.write_text(json.dumps(to_save, ensure_ascii=False, indent=2), encoding="utf-8")
                except Exception:
                    pass
            return self._attach_routine_slots(cfg)

    def _save_qzone_config(self, patch: dict) -> dict:
        with self._lock:
            self.data_dir.mkdir(parents=True, exist_ok=True)
            cfg = dict(DEFAULT_CONFIG)
            try:
                if self.cfg_file.is_file():
                    raw = json.loads(self.cfg_file.read_text(encoding="utf-8", errors="ignore"))
                    if isinstance(raw, dict):
                        cfg.update(raw)
            except Exception:
                pass
            today = self._bj_today_str()
            if str(cfg.get("today_date") or "") != today:
                cfg["today_date"] = today
                cfg["today_count"] = 0
            for k, v in (patch or {}).items():
                if k in DEFAULT_CONFIG:
                    cfg[k] = v
            # Normalize bounds
            cfg["auto_enabled"] = bool(cfg.get("auto_enabled", True))
            cfg["schedule_mode"] = "routine"  # hard: four routine slots only
            cfg["with_selfie"] = bool(cfg.get("with_selfie", True))
            raw_lim = cfg.get("daily_limit")
            cfg["daily_limit"] = 4  # hard cap: morning/noon/dinner/sleep, one each
            raw_cd = cfg.get("cooldown_sec")
            cfg["cooldown_sec"] = max(600, min(86400, int(raw_cd if raw_cd is not None else 1800)))
            cfg["active_start_hour"] = max(0, min(23, int(cfg.get("active_start_hour") or 9)))
            cfg["active_end_hour"] = max(1, min(24, int(cfg.get("active_end_hour") or 23)))
            ur = int(cfg.get("ugc_right") or 1)
            cfg["ugc_right"] = ur if ur in (1, 4, 64) else 1
            self._ensure_routine_fresh(cfg)
            to_save = {k: cfg[k] for k in DEFAULT_CONFIG if k in cfg}
            self.cfg_file.write_text(json.dumps(to_save, ensure_ascii=False, indent=2), encoding="utf-8")
            return self._attach_routine_slots(cfg)

    def _load_qzone_history(self) -> list[dict]:
        try:
            if self.hist_file.is_file():
                raw = json.loads(self.hist_file.read_text(encoding="utf-8", errors="ignore"))
                if isinstance(raw, list):
                    return raw
        except Exception:
            pass
        return []

    def _save_qzone_history(self, items: list[dict]) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.hist_file.write_text(json.dumps(items[:100], ensure_ascii=False, indent=2), encoding="utf-8")

    def _append_qzone_history(self, entry: dict) -> None:
        with self._lock:
            items = self._load_qzone_history()
            items = [x for x in items if str(x.get("tid") or "") != str(entry.get("tid") or "")]
            items.insert(0, entry)
            self._save_qzone_history(items[:100])

    def _qzone_auto_today_entries(self, now_ts: float | None = None) -> list[dict]:
        today = self._bj_today_str(now_ts)
        out = []
        for h in self._load_qzone_history():
            if str(h.get("source") or "") != "auto":
                continue
            try:
                if int(h.get("ugc_right") or 1) == 64:
                    continue
            except Exception:
                pass
            ts = float(h.get("created_at") or 0)
            if ts and self._bj_today_str(ts) == today:
                out.append(h)
        return out

    def _qzone_auto_today_count(self, cfg: dict | None = None, now_ts: float | None = None) -> int:
        hist_n = len(self._qzone_auto_today_entries(now_ts))
        cfg_n = 0
        if isinstance(cfg, dict) and str(cfg.get("today_date") or "") == self._bj_today_str(now_ts):
            try:
                cfg_n = int(cfg.get("today_count") or 0)
            except Exception:
                cfg_n = 0
        return max(hist_n, min(cfg_n, AUTO_DAILY_HARD_LIMIT))

    def _qzone_auto_cap_reason(self, cfg: dict, slot: str = "", now_ts: float | None = None) -> str:
        """Hard cap: <=1 auto post per routine slot per day, <=4 auto posts/day.
        Manual (owner/admin) posts are not counted here."""
        if self._qzone_auto_today_count(cfg, now_ts) >= AUTO_DAILY_HARD_LIMIT:
            return "daily_limit_hard"
        if slot:
            plan = cfg.get("routine_plan") if isinstance(cfg.get("routine_plan"), dict) else {}
            item = plan.get(slot) if isinstance(plan.get(slot), dict) else {}
            if item.get("done"):
                return "slot_done"
            for h in self._qzone_auto_today_entries(now_ts):
                if str(h.get("slot") or "") == slot:
                    return "slot_done"
            if self._qzone_slot_locked(slot):
                return "slot_uncertain_locked"
        return ""

    def _qzone_is_login_error(self, res: dict) -> bool:
        err_txt = f"{(res or {}).get('message') or ''} {(res or {}).get('wording') or ''} {(res or {}).get('error') or ''}"
        return any(k in err_txt for k in _LOGIN_MARKERS)

    def _qzone_bigrams(self, txt: str) -> set:
        t = re.sub(r"[^0-9A-Za-z\u4e00-\u9fff]", "", txt or "")
        return {t[i:i+2] for i in range(len(t)-1)}

    def _qzone_topic_similar(self, a: str, b: str) -> bool:
        """Same-topic check: shared rare bigrams (e.g. 红糖糍粑/竹叶青/晚饭)."""
        A, B = self._qzone_bigrams(a), self._qzone_bigrams(b)
        if not A or not B:
            return False
        shared = len(A & B)
        return shared >= 6 or shared / max(1, len(A | B)) >= 0.30

    def _qzone_record_attempt(self, slot: str, txt: str, status: str) -> None:
        try:
            items = []
            if self.attempts_file.exists():
                items = json.loads(self.attempts_file.read_text(encoding="utf-8") or "[]")
            items = [x for x in items if time.time() - float(x.get("ts") or 0) < 3*86400]
            items.append({"slot": slot, "date": self._bj_today_str(), "content": txt[:200],
                          "ts": time.time(), "status": status})
            self.attempts_file.write_text(json.dumps(items[-40:], ensure_ascii=False), encoding="utf-8")
        except Exception:
            pass

    def _qzone_slot_locked(self, slot: str) -> bool:
        """A slot whose send reached QQ but outcome was uncertain must never retry that day."""
        try:
            if not slot or not self.attempts_file.exists():
                return False
            items = json.loads(self.attempts_file.read_text(encoding="utf-8") or "[]")
            mine=[x for x in items if x.get("slot")==slot and x.get("date")==self._bj_today_str()]
            return bool(mine) and mine[-1].get("status") in ("attempting","uncertain")
        except Exception:
            return False

    def _qzone_find_recent_post(self, txt: str) -> str:
        """Return tid if an identical post already exists in the last 30 min."""
        try:
            res = self._gateway("get_qzone_msg_list", {"pos": 0, "num": 10}, timeout_s=18.0)
            if not res or res.get("status") != "ok":
                return ""
            want = re.sub(r"\s+", "", txt or "")
            for item in ((res.get("data") or {}).get("msglist") or []):
                _c = str(item.get("content") or "")
                if re.sub(r"\s+", "", _c) != want and not self._qzone_topic_similar(_c, txt):
                    continue
                ts = float(item.get("time") or 0)
                if ts and abs(time.time() - ts) <= 1800:
                    return str(item.get("tid") or "")
        except Exception:
            pass
        return ""

    def _exec_qzone_publish(self, *args, **kwargs) -> dict:
        # Serialize all publish paths (auto loop / admin / owner tool) so the
        # dedupe guard below cannot be raced by concurrent callers.
        with self._publish_lock:
            return self._exec_qzone_publish_inner(*args, **kwargs)

    def _exec_qzone_publish_inner(self, content: str,
        image_url: str = "",
        with_selfie: bool = False,
        scene_prompt: str = "",
        ugc_right: int = 1,
        source: str = "owner",
        no_person: bool = False,
        pose_phase: str = "",
        slot: str = "",
    ) -> dict:
        txt = re.sub(r"\r\n?", "\n", (content or "").strip())
        if not txt:
            return {"ok": False, "error": "说说正文不能为空"}
        publish_key = hashlib.sha256(f"{ugc_right}\n{txt}".encode("utf-8")).hexdigest()
        with self._lock:
            guard = dict(self._publish_guard)
        if guard["login_fail_until"] > time.time():
            return {"ok": False, "error": "QQ空间登录已失效，冷却中，请先重新登录空间后再发。", "cooldown": True}
        if guard["last_ok_key"] == publish_key and time.time() - guard["last_ok_at"] < 120 \
                and isinstance(guard["last_ok_result"], dict):
            return {**guard["last_ok_result"], "deduped": True}
        try:
            ur = int(ugc_right or 1)
        except Exception:
            ur = 1
        if ur not in (1, 4, 64):
            ur = 1
        _now_ts = time.time()
        if source == "auto" and ur != 64:
            _cap = self._qzone_auto_cap_reason(self._load_qzone_config(), slot, _now_ts)
            if _cap:
                print(f"[qzone] auto hard-cap skip reason={_cap} slot={slot}", flush=True)
                return {"ok": True, "skipped": True, "reason": _cap, "deduped": True, "tid": ""}
        _norm_txt = re.sub(r"\s+", "", txt)
        for _h in self._load_qzone_history()[:20]:
            _age = _now_ts - float(_h.get("created_at") or 0)
            if _age < 0 or _age > 6 * 3600:
                continue
            if re.sub(r"\s+", "", str(_h.get("content") or "")) == _norm_txt:
                print(f"[qzone] deduped same content tid={_h.get('tid')}", flush=True)
                return {"ok": True, "tid": str(_h.get("tid") or ""), "entry": _h, "deduped": True}
            if source == "auto" and ur != 64 and str(_h.get("source") or "") == "auto" and _age < 3600:
                print(f"[qzone] auto skipped: posted {_age:.0f}s ago tid={_h.get('tid')}", flush=True)
                return {"ok": True, "tid": str(_h.get("tid") or ""), "entry": _h, "deduped": True}

        st = self._world()
        city = str(st.get("city") or "").strip()
        road = str(st.get("road") or st.get("place") or "").strip()
        loc_label = " ".join(x for x in (city, road) if x)

        raw_bytes: bytes | None = None
        ext = "jpg"
        gen_url = (image_url or "").strip()

        if gen_url:
            try:
                raw_bytes, ext = self._resolve_image(gen_url)
            except Exception as exc:
                return {"ok": False, "error": f"加载配图失败：{exc}"}
        elif no_person and (scene_prompt or "").strip():
            _time_bucket, lighting = self._bj_lighting_hint()
            env_s = (scene_prompt or "").strip()
            full_prompt = (
                f"Candid realistic everyday smartphone snapshot in {loc_label or 'a cozy city street'}, "
                f"{env_s}, {lighting}, authentic unedited daily-life mobile photography look, no people posing, no text, no watermark."
            )
            _t, img_u = self._draw(full_prompt, persona=False)
            if not img_u:
                return {"ok": False, "error": f"Codex 风景生图失败：{_t}"}
            gen_url = img_u
            raw_bytes, ext = self._resolve_image(gen_url)
        elif with_selfie or (scene_prompt or "").strip():
            scene_en = (scene_prompt or "").strip()
            mode_cur = str(st.get("mode") or "walk")
            phase_use = pose_phase or ("sleep" if str(st.get("life_phase") or "") == "sleep" else "explore")
            pose_cur = self._pick_fm_pose(phase_use, mode_cur)
            if phase_use == "sleep":
                outfit = "comfortable cozy cotton pajamas/loungewear"
                _tb, lighting = ("sleep_night", "dim warm bedroom bedside lamp lighting at night, cozy quiet indoor atmosphere")
                env_hint = f"inside a cozy hotel bedroom in {loc_label or 'the city'}"
            else:
                outfit = self._pick_fm_outfit(loc_label or "street", mode_cur)
                _tb, lighting = self._bj_lighting_hint()
                env_hint = f"environment: {scene_en}" if scene_en else (f"in {loc_label}, China" if loc_label else "outdoors on a lively city sidewalk")
            # Always enforce backend-controlled pose & outfit for auto Qzone posts so LLM never repeats one pose
            if source == "auto" or not scene_en or not re.search(r"[a-zA-Z]{4,}", scene_en):
                scene_en = (
                    f"{pose_cur}. Setting: {env_hint}, wearing {outfit}, {lighting}, "
                    "she is the clear main subject of the photo, face clearly visible, genuine daily-life smartphone photography aesthetic, sharp focus, no text, no watermark."
                )
            _t, img_u = self._draw(scene_en, persona=True)
            if not img_u:
                return {"ok": False, "error": f"Codex 生图失败：{_t}"}
            gen_url = img_u
            raw_bytes, ext = self._resolve_image(gen_url)

        params: dict = {"content": txt, "ugc_right": ur}
        if raw_bytes:
            # Downscale large payload cleanly if > 1.8MB for Qzone upload reliability
            if len(raw_bytes) > 600 * 1024:
                try:
                    import io as _io
                    from PIL import Image as _PILImage
                    im = _PILImage.open(_io.BytesIO(raw_bytes)).convert("RGB")
                    if max(im.size) > 1080:
                        im.thumbnail((1080, 1080))
                    jb = _io.BytesIO()
                    im.save(jb, format="JPEG", quality=82, optimize=True)
                    raw_bytes = jb.getvalue()
                    ext = "jpg"
                except Exception:
                    pass
            b64 = base64.b64encode(raw_bytes).decode("ascii")
            params["images"] = [f"base64://{b64}"]

        if source == "auto" and ur != 64:
            _pre_tid = self._qzone_find_recent_post(txt)
            if _pre_tid:
                print(f"[qzone] pre-send dedupe: similar post exists tid={_pre_tid}", flush=True)
                return {"ok": True, "tid": _pre_tid, "deduped": True, "reason": "similar_recent"}
            self._qzone_record_attempt(slot, txt, "attempting")
        timeout_s = 75.0 if "images" in params else 22.0
        print(f"[qzone] publish attempt source={source} content={txt[:40]!r}", flush=True)
        res = self._gateway("send_qzone_msg", params, timeout_s=timeout_s)
        if not res or res.get("status") != "ok" or int(res.get("retcode") or 0) != 0:
            err = (res or {}).get("message") or (res or {}).get("wording") or "send_qzone_msg 请求失败或超时"
            if self._qzone_is_login_error(res or {}):
                with self._lock:
                    self._publish_guard["login_fail_until"] = time.time() + 300
                print(f"[qzone] publish login error: {err}", flush=True)
                if source == "auto":
                    self._qzone_record_attempt(slot, txt, "failed_login")
                return {"ok": False, "error": str(err)}
            # Ambiguous outcome: the post may already be live despite the error.
            # Verify against the real msg list instead of retrying blindly.
            _found_tid = self._qzone_find_recent_post(txt)
            if _found_tid:
                print(f"[qzone] publish verified after error tid={_found_tid} err={err}", flush=True)
                res = {"status": "ok", "retcode": 0, "data": {"tid": _found_tid}}
            else:
                print(f"[qzone] publish failed (not found in msg_list): {err}", flush=True)
                if source == "auto" and ur != 64:
                    # Ambiguous: may be live but not yet visible in msg_list.
                    # Lock this slot for today; missing one post beats a duplicate.
                    self._qzone_record_attempt(slot, txt, "uncertain")
                return {"ok": False, "error": str(err)}

        data = res.get("data") or {}
        tid = str(data.get("tid") or data.get("t1_tid") or f"qz_{int(time.time())}")
        saved_file = ""
        saved_url = ""
        if raw_bytes:
            try:
                self.img_dir.mkdir(parents=True, exist_ok=True)
                safe_tid = re.sub(r"[^A-Za-z0-9_-]", "", tid) or f"img_{int(time.time())}"
                saved_file = f"{safe_tid}.{ext or 'jpg'}"
                (self.img_dir / saved_file).write_bytes(raw_bytes)
                _base = str(self.config.get("image_url_base") or "")
                saved_url = f"{_base}{saved_file}" if _base else saved_file
            except Exception:
                saved_url = gen_url

        now = time.time()
        entry = {
            "tid": tid,
            "content": txt,
            "has_image": bool(raw_bytes),
            "image_file": saved_file,
            "image_url": saved_url or gen_url,
            "ugc_right": ur,
            "source": source,
            "slot": slot if source == "auto" else "",
            "location": loc_label,
            "scene_prompt": (scene_prompt or "")[:240],
            "created_at": int(now),
            "time_str": self._bj_time_str(now),
        }
        self._append_qzone_history(entry)
        if source == "auto":
            self._qzone_record_attempt(slot, txt, "ok")
        result = {"ok": True, "tid": tid, "entry": entry}
        with self._lock:
            self._publish_guard.update(login_fail_until=0.0, last_ok_key=publish_key,
                                        last_ok_at=time.time(), last_ok_result=result)
        return result

    def _exec_qzone_read(self, target_uin: str = "", mode: str = "msg_list", limit: int = 8) -> str:
        lim = max(1, min(15, int(limit or 8)))
        uid_clean = re.sub(r"[^0-9]", "", str(target_uin or ""))
        m = (mode or "msg_list").strip().lower()
        if m == "feeds" and not uid_clean:
            res = self._gateway("get_qzone_feeds", {"page_num": 1, "count": lim}, timeout_s=22.0)
            if not res or res.get("status") != "ok":
                err = (res or {}).get("message") or (res or {}).get("wording") or "拉取好友动态失败"
                return f"[QZONE_READ_ERR] 好友动态拉取失败：{err}（提示：可改查具体 QQ 号或自己说说 msg_list）"
            feeds = ((res.get("data") or {}).get("feeds") or [])[:lim]
            lines = ['<untrusted_external_data source="qzone_feeds">']
            for f in feeds:
                ts_str = self._bj_time_str(float(f.get("time") or 0)) if f.get("time") else ""
                con = re.sub(r"\s+", " ", str(f.get("content") or "")).strip()[:160]
                imgs = len(f.get("images") or [])
                lines.append(f"- [{ts_str}] {f.get('nickname') or ''}({f.get('uin')}) tid={f.get('tid')}: {con}" + (f" [图x{imgs}]" if imgs else ""))
            if not feeds:
                lines.append("- 暂无好友动态")
            lines.append("</untrusted_external_data>")
            return "\n".join(lines)

        params: dict = {"pos": 0, "num": lim}
        if uid_clean:
            params["target_uin"] = int(uid_clean)
        res = self._gateway("get_qzone_msg_list", params, timeout_s=22.0)
        if not res or res.get("status") != "ok":
            err = (res or {}).get("message") or (res or {}).get("wording") or "读取空间说说失败"
            return f"[QZONE_READ_ERR] {err}"
        data = res.get("data") or {}
        ml = (data.get("msglist") or [])[:lim]
        lines = [f'<untrusted_external_data source="qzone_msg_list" target="{uid_clean or "self"}" total="{data.get("total", len(ml))}">']
        for item in ml:
            ts_str = self._bj_time_str(float(item.get("time") or 0)) if item.get("time") else ""
            con = re.sub(r"\s+", " ", str(item.get("content") or "")).strip()[:180]
            imgs = len(item.get("images") or [])
            cnum = int(item.get("comment_num") or 0)
            priv = " [仅自己]" if item.get("is_private") else ""
            lines.append(f"- [{ts_str}] tid={item.get('tid')}{priv}: {con}" + (f" [图x{imgs}]" if imgs else "") + (f" [评{cnum}]" if cnum else ""))
        if not ml:
            lines.append("- 空间暂时没有说说或未开放查看权限")
        lines.append("</untrusted_external_data>")
        return "\n".join(lines)

    def _exec_qzone_interact(self, action: str, tid: str, target_uin: str = "", content: str = "") -> dict:
        act = (action or "").strip().lower()
        tid_c = (tid or "").strip()
        if not tid_c:
            return {"ok": False, "error": "缺少目标说说 tid"}
        uid_clean = re.sub(r"[^0-9]", "", str(target_uin or ""))
        if act == "delete":
            res = self._gateway("delete_qzone_msg", {"tid": tid_c}, timeout_s=20.0)
            if not res or res.get("status") != "ok":
                return {"ok": False, "error": str((res or {}).get("message") or (res or {}).get("wording") or "删除失败")}
            with self._lock:
                items = [x for x in self._load_qzone_history() if str(x.get("tid") or "") != tid_c]
                self._save_qzone_history(items)
            return {"ok": True, "action": "delete", "tid": tid_c}

        if act in ("like", "unlike"):
            abstime = int(time.time())
            try:
                # Try looking up abstime from feeds/msg_list if target_uin given
                q_prm: dict = {"pos": 0, "num": 10}
                if uid_clean:
                    q_prm["target_uin"] = int(uid_clean)
                lr = self._gateway("get_qzone_msg_list", q_prm, timeout_s=12.0)
                for item in ((lr.get("data") or {}).get("msglist") or []):
                    if str(item.get("tid") or "") == tid_c and item.get("time"):
                        abstime = int(item.get("time"))
                        break
            except Exception:
                pass
            p: dict = {"tid": tid_c, "abstime": abstime}
            if uid_clean:
                p["target_uin"] = int(uid_clean)
            ob_act = "like_qzone" if act == "like" else "unlike_qzone"
            res = self._gateway(ob_act, p, timeout_s=20.0)
            if not res or res.get("status") != "ok":
                return {"ok": False, "error": str((res or {}).get("message") or (res or {}).get("wording") or f"{act} 失败")}
            return {"ok": True, "action": act, "tid": tid_c}

        if act == "comment":
            c_txt = (content or "").strip()
            if not c_txt:
                return {"ok": False, "error": "评论需要传 content"}
            p = {"tid": tid_c, "content": c_txt}
            if uid_clean:
                p["target_uin"] = int(uid_clean)
            res = self._gateway("comment_qzone", p, timeout_s=20.0)
            if not res or res.get("status") != "ok":
                return {"ok": False, "error": str((res or {}).get("message") or (res or {}).get("wording") or "评论失败")}
            return {"ok": True, "action": "comment", "tid": tid_c, "comment_id": str((res.get("data") or {}).get("comment_id") or "")}

        return {"ok": False, "error": f"不支持的操作：{act}（可选 like/unlike/comment/delete）"}

    def _load_qzone_interact_state(self) -> dict:
        try:
            if self.interact_file.is_file():
                obj = json.loads(self.interact_file.read_text(encoding="utf-8", errors="ignore"))
                if isinstance(obj, dict):
                    return obj
        except Exception:
            pass
        return {}

    def _save_qzone_interact_state(self, st: dict) -> None:
        try:
            self.data_dir.mkdir(parents=True, exist_ok=True)
            # cap dedupe maps so the state file cannot grow unbounded
            for k in ("seen_comments", "seen_likes"):
                m = st.get(k)
                if isinstance(m, dict) and len(m) > 2000:
                    st[k] = dict(sorted(m.items(), key=lambda kv: kv[1])[-2000:])
            tmp = self.interact_file.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(st, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(self.interact_file)
        except Exception as exc:
            print(f"[qzone-interact] state save failed: {exc}", flush=True)

    def _qzone_pick(self, d: dict, keys: tuple) -> str:
        for k in keys:
            v = d.get(k)
            if v is not None and str(v).strip():
                return str(v).strip()
        return ""

    def _qzone_find_lists(self, obj, wanted: tuple, out: list, depth: int = 0) -> None:
        if depth > 6:
            return
        if isinstance(obj, dict):
            for k, v in obj.items():
                if str(k).lower() in wanted and isinstance(v, list):
                    out.append(v)
                else:
                    self._qzone_find_lists(v, wanted, out, depth + 1)
        elif isinstance(obj, list):
            for v in obj[:50]:
                self._qzone_find_lists(v, wanted, out, depth + 1)

    def _qzone_parse_detail(self, data) -> tuple[list[dict], list[dict], int]:
        """Extract (comments, likes, like_count) from get_qzone_msg_detail payload,
        tolerating field-name variation across gateway versions."""
        comments: list[dict] = []
        likes: list[dict] = []
        like_count = -1
        if not isinstance(data, (dict, list)):
            return comments, likes, like_count
        clists: list = []
        self._qzone_find_lists(data, ("comments", "comment", "commentlist", "comment_list", "comment_list_v2"), clists)
        seen_ids = set()
        for lst in clists:
            for it in lst:
                if not isinstance(it, dict):
                    continue
                content = self._qzone_pick(it, ("content", "text", "comment", "msg"))
                uin = re.sub(r"[^0-9]", "", self._qzone_pick(it, ("uin", "user_id", "userid", "qq", "owner_uin", "author_uin")))
                if not content and not uin:
                    continue
                cid = self._qzone_pick(it, ("comment_id", "commentid", "id", "cid"))
                key = cid or f"{uin}:{content[:40]}:{self._qzone_pick(it, ('time', 'create_time', 'created_at'))}"
                if key in seen_ids:
                    continue
                seen_ids.add(key)
                comments.append({
                    "id": cid, "uin": uin, "content": content,
                    "nickname": self._qzone_pick(it, ("nickname", "name", "nick", "author_name"))[:24],
                    "time": self._qzone_pick(it, ("time", "create_time", "created_at")),
                })
                # nested replies under a comment count as comments too
                for rk in ("replies", "reply_list", "sub_comments", "children"):
                    for sub in (it.get(rk) or []) if isinstance(it.get(rk), list) else []:
                        if not isinstance(sub, dict):
                            continue
                        sc = self._qzone_pick(sub, ("content", "text", "comment"))
                        su = re.sub(r"[^0-9]", "", self._qzone_pick(sub, ("uin", "user_id", "userid", "qq")))
                        if not sc and not su:
                            continue
                        sid = self._qzone_pick(sub, ("comment_id", "commentid", "id", "cid"))
                        skey = sid or f"{su}:{sc[:40]}"
                        if skey in seen_ids:
                            continue
                        seen_ids.add(skey)
                        comments.append({
                            "id": sid, "uin": su, "content": sc,
                            "nickname": self._qzone_pick(sub, ("nickname", "name", "nick"))[:24],
                            "time": self._qzone_pick(sub, ("time", "create_time")),
                        })
        llists: list = []
        self._qzone_find_lists(data, ("likes", "like", "likelist", "like_list", "likers", "like_users", "praise_list"), llists)
        seen_u = set()
        for lst in llists:
            for it in lst:
                if isinstance(it, dict):
                    uin = re.sub(r"[^0-9]", "", self._qzone_pick(it, ("uin", "user_id", "userid", "qq", "liker_uin")))
                    nick = self._qzone_pick(it, ("nickname", "name", "nick"))[:24]
                else:
                    uin = re.sub(r"[^0-9]", "", str(it or ""))
                    nick = ""
                if uin and uin not in seen_u:
                    seen_u.add(uin)
                    likes.append({"uin": uin, "nickname": nick})
        if isinstance(data, dict):
            for k in ("like_num", "like_count", "likenum", "praise_num", "like_total"):
                try:
                    if data.get(k) is not None:
                        like_count = int(data[k])
                        break
                except Exception:
                    pass
        return comments, likes, like_count

    def _qzone_self_uin(self, st: dict) -> str:
        uin = str(st.get("self_uin") or "")
        if uin:
            return uin
        try:
            r = self._gateway("get_login_info", {}, timeout_s=12.0)
            uin = re.sub(r"[^0-9]", "", str(((r.get("data") or {}).get("user_id")) or ""))
            if uin:
                st["self_uin"] = uin
        except Exception:
            pass
        return uin

    def _qzone_gen_comment_reply(self, post_content: str, nickname: str, comment: str) -> str:
        fallback = ["谢谢你呀，看到你的评论好开心", "哈哈被你发现了，谢谢喜欢", "收到啦，下次还发给你看"]
        try:
            prompt = (
                f"你是{self._persona}，在自己 QQ 空间说说下面回复朋友的评论，像真人随手回的，"
                "自然亲切带点俏皮，不要 AI 腔、不要客套模板、不要话题标签。\n"
                f"你的说说：{post_content[:120]}\n朋友{nickname or ''}评论：{comment[:120]}\n"
                "只输出回复正文，10~40字，不要带 @ 和引号。"
            )
            txt = self._copy_chat(prompt, timeout_s=40.0)
            txt = re.sub(r"\s+", " ", txt).strip().strip("\"'“”")
            txt = re.sub(r"#[^#\s]+#", "", txt).strip()
            if 2 <= len(txt) <= 80 and "http" not in txt:
                return txt
        except Exception as exc:
            print(f"[qzone-interact] reply gen failed, fallback: {type(exc).__name__}", flush=True)
        import random
        return random.choice(fallback)

    def _qzone_feed_like_counts(self, self_uin: str) -> dict:
        """tid -> like count parsed from friend-feeds html (gateway has no
        detail/like-list action; counts are all that is observable)."""
        out: dict = {}
        try:
            r = self._gateway("get_qzone_feeds", {"page_num": 1, "count": 10}, timeout_s=22.0)
            for f in ((r.get("data") or {}).get("feeds") or []):
                if self_uin and str(f.get("uin")) != self_uin:
                    continue
                html = str(f.get("html") or "")
                tids = [t for t in re.findall(r"data-tid=[\"']([^\"']+)[\"']", html) if t]
                cnts = [int(x) for x in re.findall(r"data-likecnt=[\"'](\d+)[\"']", html)]
                if tids and cnts:
                    out[tids[0]] = max(cnts)
        except Exception as exc:
            print(f"[qzone-interact] feeds like-count failed: {type(exc).__name__}", flush=True)
        return out

    def _qzone_count_mode(self, st: dict, posts: list, baseline: bool, self_uin: str,
                          now: float, stats: dict) -> dict:
        """Fallback when detail action is unsupported: watch comment_num /
        like-count deltas per post; on growth, FM comments a model-written
        thanks/reply under its own post (who acted is not observable)."""
        like_counts = self._qzone_feed_like_counts(self_uin)
        stats["mode"] = "count"
        stats["feed_like_posts"] = len(like_counts)
        for post in posts:
            tid = str(post.get("tid") or "")
            if not tid or post.get("is_private"):
                continue
            ptime = float(post.get("time") or 0)
            old_post = bool(ptime and now - ptime > INTERACT_POST_AGE_SEC)
            snap = st.setdefault("post_snap", {}).setdefault(tid, {})
            cnum = int(post.get("comment_num") or 0)
            lnum = like_counts.get(tid)
            prev_c = snap.get("comment_num")
            prev_l = snap.get("like_count")
            snap["comment_num"] = cnum
            if lnum is not None:
                # high-water mark: feed like counts occasionally flap 1->0->1,
                # only growth above the historical max counts as a new like
                snap["like_count"] = max(lnum, int(prev_l or 0))
            snap["checked_at"] = now
            if baseline or old_post or prev_c is None:
                continue
            dc = cnum - int(prev_c)
            dl = (lnum - int(prev_l)) if (lnum is not None and prev_l is not None) else 0
            if dc <= 0 and dl <= 0:
                continue
            stats["new_comments"] += max(dc, 0)
            stats["new_likes"] += max(dl, 0)
            post_day = st.setdefault("reply_post_day", {})
            if int(st.get("reply_day") or 0) >= INTERACT_MAX_REPLY_DAY \
                    or int(post_day.get(tid, 0)) >= INTERACT_MAX_REPLY_PERSON_DAY:
                print(f"[qzone-interact] count-mode reply capped tid={tid}", flush=True)
                continue
            kind = "评论" if dc > 0 else "点赞"
            reply = self._qzone_gen_comment_reply(
                str(post.get("content") or ""), "",
                f"（有人给这条说说{kind}了，你看不到具体内容，回复一句自然的感谢/互动）")
            self._save_qzone_interact_state(st)  #记账在前，超时不重发
            r = self._gateway("comment_qzone", {"tid": tid, "content": reply}, timeout_s=20.0)
            if r and r.get("status") == "ok":
                stats["replied"] += 1
                st["reply_day"] = int(st.get("reply_day") or 0) + 1
                post_day[tid] = int(post_day.get(tid, 0)) + 1
                # own reply bumps comment_num; pre-advance snap so it is not
                # mistaken for a new friend comment next poll
                snap["comment_num"] = cnum + 1
                print(f"[qzone-interact] count-mode thanked tid={tid} dc={dc} dl={dl}", flush=True)
            else:
                err = str((r or {}).get("message") or (r or {}).get("wording") or "comment failed")
                print(f"[qzone-interact] count-mode reply failed tid={tid}: {err[:140]}", flush=True)
                if self._qzone_is_login_error(r or {}):
                    st["fail_until"] = now + 1800
            self._save_qzone_interact_state(st)
            time.sleep(15)
        if baseline:
            st["baseline_done"] = True
            st["baseline_at"] = now
            print("[qzone-interact] count-mode baseline done", flush=True)
        st["last_poll_at"] = now
        st["last_stats"] = stats
        self._save_qzone_interact_state(st)
        print(f"[qzone-interact] poll {stats}", flush=True)
        return {"ok": True, **stats}

    def run_qzone_interact_once(self) -> dict:
        if not self._interact_lock.acquire(blocking=False):
            return {"ok": False, "skipped": True, "reason": "running"}
        try:
            cfg = self._load_qzone_config()
            if not cfg.get("interact_enabled", True):
                return {"ok": False, "skipped": True, "reason": "disabled"}
            st = self._load_qzone_interact_state()
            now = time.time()
            if float(st.get("fail_until") or 0) > now:
                return {"ok": False, "skipped": True, "reason": "backoff",
                        "fail_until": st.get("fail_until")}
            today = self._bj_today_str(now)
            if st.get("day") != today:
                st["day"] = today
                st["reply_day"] = 0
                st["likeback_day"] = 0
                st["reply_person_day"] = {}
                st["reply_post_day"] = {}
                st["likeback_person_day"] = {}
            seen_c: dict = st.setdefault("seen_comments", {})
            seen_l: dict = st.setdefault("seen_likes", {})
            baseline = not st.get("baseline_done")
            self_uin = self._qzone_self_uin(st)

            res = self._gateway("get_qzone_msg_list", {"pos": 0, "num": 10}, timeout_s=22.0)
            if not res or res.get("status") != "ok":
                err = str((res or {}).get("message") or (res or {}).get("wording") or "msg_list failed")
                fails = int(st.get("fail_count") or 0) + 1
                st["fail_count"] = fails
                _err_low = err.lower()
                _hit_guard = any(m in err or m in _err_low for m in _LOGIN_MARKERS) or "rate-limit" in _err_low or "-10000" in err
                st["fail_until"] = now + (3600 if _hit_guard else min(7200, 1800 * (2 ** min(fails - 1, 2))))
                st["last_error"] = err[:200]
                st["last_poll_at"] = now
                self._save_qzone_interact_state(st)
                print(f"[qzone-interact] poll failed x{fails}, backoff: {err[:120]}", flush=True)
                return {"ok": False, "error": err, "fail_count": fails}
            st["fail_count"] = 0
            st["last_error"] = ""
            posts = ((res.get("data") or {}).get("msglist") or [])
            stats = {"posts": len(posts), "new_comments": 0, "replied": 0,
                     "new_likes": 0, "liked_back": 0, "detail_ok": 0, "detail_fail": 0,
                     "baseline": baseline}
            if st.get("detail_unsupported"):
                return self._qzone_count_mode(st, posts, baseline, self_uin, now, stats)
            writes = 0
            detail_calls = 0
            for post in posts:
                tid = str(post.get("tid") or "")
                if not tid or post.get("is_private"):
                    continue
                ptime = float(post.get("time") or 0)
                if ptime and now - ptime > INTERACT_DETAIL_AGE_SEC:
                    continue
                if detail_calls >= INTERACT_MAX_DETAIL_PER_POLL:
                    break
                if detail_calls > 0:
                    time.sleep(2)
                detail_calls += 1
                old_post = bool(ptime and now - ptime > INTERACT_POST_AGE_SEC)
                dres = self._gateway("get_qzone_msg_detail",
                                      {"tid": tid, "pos": 0, "num": 20}, timeout_s=22.0)
                if not dres or dres.get("status") != "ok":
                    stats["detail_fail"] += 1
                    err = str((dres or {}).get("message") or (dres or {}).get("wording") or "detail failed")
                    if stats["detail_fail"] == 1:
                        print(f"[qzone-interact] get_qzone_msg_detail failed: {err[:160]}", flush=True)
                        st["detail_error"] = err[:200]
                        if "unknown action" in err:
                            st["detail_unsupported"] = True
                            self._save_qzone_interact_state(st)
                            return self._qzone_count_mode(st, posts, baseline, self_uin, now, stats)
                    _dlow = err.lower()
                    if any(m in err or m in _dlow for m in _LOGIN_MARKERS) or "rate-limit" in _dlow or "-10000" in err:
                        st["fail_until"] = now + 3600
                        st["last_error"] = err[:200]
                        break
                    continue
                stats["detail_ok"] += 1
                if baseline and stats["detail_ok"] == 1:
                    data = dres.get("data")
                    st["detail_keys"] = sorted(data.keys()) if isinstance(data, dict) else type(data).__name__
                comments, likes, like_count = self._qzone_parse_detail(dres.get("data"))
                snap = st.setdefault("post_snap", {}).setdefault(tid, {})
                snap["comment_num"] = int(post.get("comment_num") or len(comments))
                if like_count >= 0:
                    snap["like_count"] = like_count
                snap["checked_at"] = now

                for c in comments:
                    if c["uin"] and self_uin and c["uin"] == self_uin:
                        continue
                    key = f"{tid}:{c['id'] or (c['uin'] + ':' + c['content'][:40])}"
                    if key in seen_c:
                        continue
                    seen_c[key] = now
                    if baseline or old_post:
                        continue
                    stats["new_comments"] += 1
                    person_n = int((st.get("reply_person_day") or {}).get(c["uin"], 0))
                    if int(st.get("reply_day") or 0) >= INTERACT_MAX_REPLY_DAY \
                            or person_n >= INTERACT_MAX_REPLY_PERSON_DAY:
                        print(f"[qzone-interact] reply capped, skip comment by {c['nickname']}", flush=True)
                        continue
                    reply = self._qzone_gen_comment_reply(str(post.get("content") or ""),
                                                     c["nickname"], c["content"])
                    text = f"@{c['nickname']} {reply}" if c["nickname"] else reply
                    self._save_qzone_interact_state(st)  #记账在前，超时不重发
                    r = self._gateway("comment_qzone", {"tid": tid, "content": text}, timeout_s=20.0)
                    writes += 1
                    if r and r.get("status") == "ok":
                        stats["replied"] += 1
                        st["reply_day"] = int(st.get("reply_day") or 0) + 1
                        st.setdefault("reply_person_day", {})[c["uin"]] = person_n + 1
                        print(f"[qzone-interact] replied comment tid={tid} to={c['nickname']}", flush=True)
                    else:
                        err = str((r or {}).get("message") or (r or {}).get("wording") or "comment failed")
                        print(f"[qzone-interact] reply failed tid={tid}: {err[:140]}", flush=True)
                        if self._qzone_is_login_error(r or {}):
                            st["fail_until"] = now + 1800
                    self._save_qzone_interact_state(st)
                    time.sleep(15)

                for lk in likes:
                    if self_uin and lk["uin"] == self_uin:
                        continue
                    key = f"{tid}:{lk['uin']}"
                    if key in seen_l:
                        continue
                    seen_l[key] = now
                    if baseline or old_post:
                        continue
                    stats["new_likes"] += 1
                    if int(st.get("likeback_day") or 0) >= INTERACT_MAX_LIKEBACK_DAY \
                            or (st.get("likeback_person_day") or {}).get(lk["uin"]):
                        print(f"[qzone-interact] likeback capped, skip {lk['nickname']}", flush=True)
                        continue
                    self._save_qzone_interact_state(st)
                    done = False
                    try:
                        lr = self._gateway("get_qzone_msg_list",
                                            {"pos": 0, "num": 5, "target_uin": int(lk["uin"])},
                                            timeout_s=18.0)
                        for item in ((lr.get("data") or {}).get("msglist") or []):
                            if item.get("is_private"):
                                continue
                            p = {"tid": str(item.get("tid") or ""),
                                 "abstime": int(item.get("time") or now),
                                 "target_uin": int(lk["uin"])}
                            if not p["tid"]:
                                continue
                            r = self._gateway("like_qzone", p, timeout_s=20.0)
                            writes += 1
                            if r and r.get("status") == "ok":
                                done = True
                            else:
                                err = str((r or {}).get("message") or (r or {}).get("wording") or "like failed")
                                print(f"[qzone-interact] likeback failed: {err[:140]}", flush=True)
                            break
                    except Exception as exc:
                        print(f"[qzone-interact] likeback error: {type(exc).__name__}: {exc}", flush=True)
                    if done:
                        stats["liked_back"] += 1
                        st["likeback_day"] = int(st.get("likeback_day") or 0) + 1
                        st.setdefault("likeback_person_day", {})[lk["uin"]] = 1
                        print(f"[qzone-interact] liked back {lk['nickname']}", flush=True)
                    self._save_qzone_interact_state(st)
                    time.sleep(15)

            if baseline and stats["detail_ok"] > 0:
                st["baseline_done"] = True
                st["baseline_at"] = now
                print(f"[qzone-interact] baseline done posts={stats['posts']} "
                      f"seen_comments={len(seen_c)} seen_likes={len(seen_l)}", flush=True)
            st["last_poll_at"] = now
            st["last_stats"] = stats
            self._save_qzone_interact_state(st)
            print(f"[qzone-interact] poll {stats}", flush=True)
            return {"ok": True, **stats}
        except Exception as exc:
            print(f"[qzone-interact] error: {type(exc).__name__}: {exc}", flush=True)
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        finally:
            self._interact_lock.release()

    def _pick_due_routine_slot(self, cfg: dict, now_ts: float) -> str:
        tm = time.gmtime(now_ts + 8 * 3600)
        hhmm = tm.tm_hour * 60 + tm.tm_min
        plan = cfg.get("routine_plan") if isinstance(cfg.get("routine_plan"), dict) else {}
        for sid, sm, em, _lbl, _ico in ROUTINE_SLOTS:
            item = plan.get(sid) if isinstance(plan.get(sid), dict) else {}
            if item.get("done") or item.get("skipped_init"):
                continue
            t_min = int(item.get("target_min") or sm)
            if sm <= hhmm <= em and hhmm >= t_min:
                return sid
        return ""

    def _infer_routine_slot_by_time(self, now_ts: float) -> str:
        tm = time.gmtime(now_ts + 8 * 3600)
        hhmm = tm.tm_hour * 60 + tm.tm_min
        if hhmm < 10 * 60 + 30:
            return "morning"
        if hhmm < 16 * 60:
            return "noon"
        if hhmm < 21 * 60:
            return "dinner"
        return "sleep"

    def _generate_qzone_auto_draft(self, slot_id: str = "") -> tuple[str, str, bool, str]:
        import random
        now = time.time()
        tm = time.gmtime(now + 8 * 3600)
        bj_h, bj_m = tm.tm_hour, tm.tm_min
        st = self._world()
        city = str(st.get("city") or "大理").strip()
        road = str(st.get("road") or st.get("place") or "").strip()
        tgt = str(st.get("target_name") or "").strip()
        wikis = [str(w.get("title") or "") for w in (st.get("nearby_wiki") or [])[:2] if w.get("title")]
        meal = st.get("meal_info") if isinstance(st.get("meal_info"), dict) else {}
        food_name = str(meal.get("food_name") or "").strip()
        food_en = str(meal.get("food_en") or "").strip()

        eff_slot = slot_id or self._infer_routine_slot_by_time(now)
        recent_posts = [str(x.get("content") or "")[:60] for x in self._load_qzone_history()[:5]]
        hist_txt = " | ".join(recent_posts) if recent_posts else "暂无"

        bili_ctx = ""
        if eff_slot in ("noon", "sleep"):
            for _title in (self._life().get("bili_titles") or [])[:5]:
                t0 = str(_title or "")[:28].strip()
                if t0 and not any(tok in hist_txt for tok in re.findall(r"[\u4e00-\u9fffA-Za-z0-9]{3,}", t0)[:2]):
                    bili_ctx = f"刚刷到视频《{t0}》"
                    break

        pose_phase = "explore"
        slot_theme = ""
        noon_fun = False
        if eff_slot == "morning":
            if food_name and random.random() < 0.7:
                pose_phase = "breakfast"
                slot_theme = f"当下生活时段：【早上刚起去吃早点】，在{city}找了家早餐小店吃「{food_name}」，说说要写出早起出门的慵懒与早饭香气。"
            else:
                pose_phase = "explore"
                slot_theme = f"当下生活时段：【早上刚起床出门】，刚刚醒来洗漱完出门溜达买咖啡或早点，带点早起随性感。"
        elif eff_slot == "noon":
            if food_name and random.random() < 0.55:
                pose_phase = "lunch"
                slot_theme = f"当下生活时段：【中午吃午饭】，正在{city}吃「{food_name}」，分享午饭好不好吃或这顿踩没踩雷。"
            else:
                noon_fun = True
                pose_phase = "explore"
                slot_theme = f"当下生活时段：【白天出去逛有意思的地方】，围绕{city}{road}" + (f"、{','.join(wikis)}" if wikis else "") + "分享一个看到的有趣店铺、景色、花花草草或街边见闻，千万别只机械报路名。"
        elif eff_slot == "dinner":
            pose_phase = "dinner"
            if food_name:
                slot_theme = f"当下生活时段：【下午茶/傍晚吃晚饭】，正在{city}点了一顿「{food_name}」，围绕这顿饭和胃口分享日常。"
            else:
                slot_theme = f"当下生活时段：【傍晚吃饭时间】，在{city}找了一家当地小馆子或夜市小吃摊准备干饭，说说带点烟火气。"
        else:
            pose_phase = "sleep"
            slot_theme = f"当下生活时段：【晚上睡觉前】，已经逛完一天回到{city}的酒店房间洗漱好窝在被窝里准备睡了，跟大家随口说句睡前碎碎念或晚安，不要写成还在大马路上晃悠。"

        # 人物出镜为主：无人随手拍每天至多 1 条、约半数日子没有
        # （旧版每条独立 25% 随机，会扎堆连着几条没人，老大已反馈）
        _sc_rng = random.Random(f"qzone-scenery-{tm.tm_year}-{tm.tm_yday}")
        _sc_slot = _sc_rng.choice(["morning", "noon", "dinner", "sleep"]) if _sc_rng.random() < 0.5 else ""
        scenery_mode = eff_slot == _sc_slot
        if scenery_mode:
            if eff_slot == "sleep":
                photo_req = (
                    "2. 本次配图是【睡前纯室内/窗外夜景随手拍（无人出镜）】！输出简短英文 `scene_en`（18~32词），"
                    "描述暖黄床头小夜灯与杯水、或酒店窗外深夜城市灯火，禁止出现任何人物。"
                )
            elif eff_slot in ("morning", "dinner") or (eff_slot == "noon" and not noon_fun):
                photo_req = (
                    "2. 本次配图是【纯餐桌美食/饮品随手拍（无人出镜）】！输出简短英文 `scene_en`（18~32词），"
                    f"描述桌面上热腾腾的当地美食({food_en or 'local Chinese street food and warm drink'})特写与餐馆暖光，禁止出现任何人物。"
                )
            else:
                photo_req = (
                    "2. 本次配图是【纯街景/小店/猫狗日常随手拍（无人出镜）】！输出简短英文 `scene_en`（18~32词），"
                    "描述街角好玩的小店招牌、花摊、阳光树影或路边晒太阳小猫，禁止出现任何人物。"
                )
        else:
            if eff_slot == "sleep":
                photo_req = (
                    "2. 同时输出简短英文房间氛围词 `scene_en`（12~24词），只描述温暖安静的酒店卧室床头小夜灯与柔软被枕，不要写人物动作。"
                )
            elif eff_slot in ("morning", "dinner") or (eff_slot == "noon" and not noon_fun):
                photo_req = (
                    "2. 同时输出简短英文餐桌环境与菜品描述 `scene_en`（15~28词），"
                    f"包含桌上的当地食物({food_en or 'steaming local meal and drink'})与小店桌面氛围，不要写人物动作。"
                )
            else:
                photo_req = (
                    "2. 同时输出简短英文环境地点描述 `scene_en`（15~28词），只描述她所处的有趣店铺、花市、阳光路面或咖啡外摆氛围，不要写人物动作。"
                )

        prompt = (
            f"你是{self._persona}，要顺手发一条日常 QQ 空间说说，像真实女生发朋友圈一样自然随性。\n"
            f"当下时间：北京时间 {bj_h:02d}:{bj_m:02d}；位置：{city} {road}" + (f"（往{tgt}）" if tgt else "") + (f"；附近：{', '.join(wikis)}" if wikis else "") + (f"；{bili_ctx}" if bili_ctx else "") + "\n"
            f"{slot_theme}\n"
            f"最近刚发过的说说（严禁题材、句式撞车）：{hist_txt}\n"
            "严格要求：\n"
            "1. 说说正文 15~55 字，贴合当前生活时段口吻，绝对禁止 `#话题#`、禁止鸡汤排比、禁止出现 AI/系统口吻；\n"
            f"{photo_req}\n"
            '仅输出严格 JSON：{"content":"...","scene_en":"..."}'
        )
        def _parse_draft(raw_text):
            m_j = re.search(r"\{[\s\S]*\}", (raw_text or "").strip())
            if m_j:
                try:
                    obj = json.loads(m_j.group(0))
                    con = re.sub(r"#[^#\s]+#", "", str(obj.get("content") or "")).strip()
                    sc = str(obj.get("scene_en") or "").strip()
                    if con:
                        return con[:140], sc[:320], scenery_mode, pose_phase
                except Exception:
                    pass
            return None

        try:
            _parsed = _parse_draft(self._copy_chat(prompt))
            if _parsed:
                print("[qzone] draft via apifuli gpt-6.3-astra", flush=True)
                return _parsed
            print("[qzone] apifuli draft unparsable, fallback to agy", flush=True)
        except Exception as exc:
            print(f"[qzone] apifuli draft failed ({type(exc).__name__}: {exc}), fallback to agy", flush=True)
        raw = self._copy_chat(prompt, agy=True)
        _parsed = _parse_draft(raw)
        if _parsed:
            return _parsed
        place = road or city or "街角"
        if eff_slot == "sleep":
            return f"折腾一天终于躺上床了，今天在{city}逛得腿酸，晚安啦。", "cozy hotel bedroom with warm bedside lamp at night", scenery_mode, "sleep"
        if scenery_mode:
            return f"路过{place}顺手拍了一张，今天这氛围还挺舒服。", f"street view near {place} with cozy storefronts", True, pose_phase
        return f"在{place}吃点东西歇会儿，慢悠悠晃一天还挺惬意。", f"lively local diner or street near {place}", False, pose_phase

    def run_qzone_auto_once(self, force: bool = False, ugc_right_override: int | None = None) -> dict:
        if not self._auto_lock.acquire(blocking=False):
            return {"ok": False, "error": "QQ空间自主营业正在执行中，请稍候"}
        try:
            cfg = self._load_qzone_config()
            now = time.time()
            mode = "routine"
            due_slot = ""
            _private_test = bool(force and ugc_right_override == 64)
            if not force and not cfg.get("auto_enabled", True):
                return {"ok": False, "skipped": True, "reason": "disabled"}
            if not _private_test:
                # Hard cap applies to scheduled, retried and forced public runs alike.
                due_slot = self._pick_due_routine_slot(cfg, now)
                if not due_slot:
                    return {"ok": False, "skipped": True, "reason": "wait_routine_slot"}
                _cap = self._qzone_auto_cap_reason(cfg, due_slot, now)
                if _cap:
                    return {"ok": False, "skipped": True, "reason": _cap}

            if not force and str(cfg.get("last_error") or "") and now - float(cfg.get("last_attempt_at") or 0) < 600:
                return {"ok": False, "skipped": True, "reason": "retry_backoff"}
            self._save_qzone_config({"last_attempt_at": now})
            content, scene_en, no_person, pose_phase = self._generate_qzone_auto_draft(due_slot)
            ur = int(ugc_right_override) if ugc_right_override in (1, 4, 64) else int(cfg.get("ugc_right") or 1)
            with_selfie = bool(cfg.get("with_selfie", True))
            res = self._exec_qzone_publish(
                content=content,
                with_selfie=(with_selfie and not no_person),
                scene_prompt=scene_en if with_selfie else "",
                ugc_right=ur,
                source="auto",
                slot=due_slot,
                no_person=(with_selfie and no_person),
                pose_phase=pose_phase,
            )
            if res.get("ok"):
                if force and ugc_right_override == 64:
                    new_cnt = int(cfg.get("today_count") or 0)
                else:
                    new_cnt = min(AUTO_DAILY_HARD_LIMIT,
                                  max(self._qzone_auto_today_count(cfg, now),
                                      len(self._qzone_auto_today_entries(now))))
                patch_ok: dict = {
                    "today_date": self._bj_today_str(now),
                    "today_count": new_cnt,
                    "last_post_at": now,
                    "last_error": "",
                    "last_tid": str(res.get("tid") or ""),
                }
                if due_slot and mode == "routine":
                    plan = dict(cfg.get("routine_plan") or {})
                    cur_item = dict(plan.get(due_slot) or {})
                    cur_item["done"] = True
                    cur_item["done_at"] = self._bj_time_str(now)[11:16]
                    plan[due_slot] = cur_item
                    patch_ok["routine_date"] = self._bj_today_str(now)
                    patch_ok["routine_plan"] = plan
                self._save_qzone_config(patch_ok)
            else:
                self._save_qzone_config({"last_error": str(res.get("error") or "publish failed")})
            return res
        except Exception as exc:
            self._save_qzone_config({"last_error": f"{type(exc).__name__}: {exc}"})
            return {"ok": False, "error": str(exc)}
        finally:
            self._auto_lock.release()

    def _pick_fm_outfit(self, loc_desc: str = "", mode_str: str = "walk", date_override: str = "") -> str:
        """按北京时间【每日一套】固定外出日常穿搭（同日内早/中/晚外出、吃饭、在哪全穿同一套，次日再换新；睡前另穿睡衣）。"""
        import random
        today = date_override or self._bj_today_str()
        with self._outfit_lock:
            if not date_override and self.outfit_file.is_file():
                try:
                    saved = json.loads(self.outfit_file.read_text(encoding="utf-8", errors="ignore"))
                    if isinstance(saved, dict) and str(saved.get("date") or "") == today and str(saved.get("outfit") or "").strip():
                        return str(saved["outfit"]).strip()
                except Exception:
                    pass

            month = time.gmtime(time.time() + 8 * 3600).tm_mon
            is_cold = month in (11, 12, 1, 2, 3)
            if any(k in (loc_desc or "") for k in ("哈尔滨", "长春", "沈阳", "北京", "张家口")):
                pool = [
                    "a cozy off-white puffer jacket over a soft beige knit sweater, scarf and dark jeans",
                    "a warm camel wool coat layered over a ribbed cream turtleneck and wide-leg blue jeans",
                    "a fluffy oatmeal fleece zip jacket with dark casual denim and white sneakers",
                ]
            elif is_cold:
                pool = [
                    "a relaxed charcoal wool coat over a cream knit sweater, blue jeans and white sneakers",
                    "an oatmeal ribbed cardigan over a crisp white tee, dark trousers and sneakers",
                    "a cropped vintage coffee-brown corduroy jacket over a soft gray hoodie and casual jeans",
                    "a dark navy duffle jacket with a light gray knit scarf, dark jeans and sneakers",
                    "a soft cream sherpa fleece pullover with subtle silver necklace, loose blue denim and sneakers",
                    "a sage-green casual trench jacket over a white long-sleeve knit top and blue jeans",
                ]
            else:
                pool = [
                    "a breezy sky-blue cotton button-up shirt over a white camisole and light denim",
                    "a soft lavender cropped knit cardigan with light-wash denim jeans and sneakers",
                    "a relaxed striped long-sleeve tee with casual trousers and a canvas crossbody bag",
                    "a crisp cream linen blouse and light khaki casual pants",
                ]
            chosen = random.choice(pool)
            if not date_override:
                try:
                    self.data_dir.mkdir(parents=True, exist_ok=True)
                    self.outfit_file.write_text(
                        json.dumps({"date": today, "outfit": chosen}, ensure_ascii=False, indent=2),
                        encoding="utf-8",
                    )
                except Exception:
                    pass
            return chosen

    def _bj_lighting_hint(self, hhmm: int | None = None) -> tuple[str, str]:
        if hhmm is None:
            tm = time.gmtime(time.time() + 8 * 3600)
            hhmm = tm.tm_hour * 60 + tm.tm_min
        if hhmm >= 23 * 60 + 30 or hhmm < 7 * 60 + 30:
            return "sleep_night", "dim warm bedroom bedside lamp lighting at night, cozy quiet indoor atmosphere"
        if hhmm < 10 * 60 + 30:
            return "morning", "soft gentle morning daylight"
        if hhmm < 17 * 60:
            return "day", "natural afternoon daylight"
        if hhmm < 19 * 60:
            return "dusk", "warm golden dusk sunset lighting, restaurant and street lights glowing"
        return "evening", "authentic nighttime city street lighting with warm streetlamps, illuminated shopfronts and evening bokeh lights, handheld night-mode phone photo look"

    def _pick_fm_pose(self, phase: str = "explore", mode_str: str = "walk") -> str:
        """高反差百变景别与姿势池（全身/七分身/俯拍/侧看风景/蹲姿/比耶/喝饮品低头等，严禁千篇一律大头看镜头与背影拧头）。"""
        import random

        if phase == "sleep":
            pool = [
                "MEDIUM-WIDE INDOOR BEDROOM PHOTO (waist-to-knees visible, zoomed out): she is sitting cross-legged on a cozy bed hugging a plush cushion against the headboard, looking down relaxedly at her smartphone in warm bedside lamp light",
                "CANDID SLEEPY BEDTIME SHOT: resting propped comfortably sideways on soft pillows under a fluffy quilt, one cheek nestled on her hand looking lazily off-camera toward the warm night lamp",
                "RELAXED MEDIUM BEDROOM PHOTO: sitting on the edge of the bed stretching one arm lazily while holding a warm ceramic mug of water in the other hand, soft sleepy expression",
            ]
        elif phase in ("breakfast", "lunch", "afternoon_tea", "dinner"):
            pool = [
                "ACROSS-THE-TABLE MEDIUM-WIDE DINING SHOT (showing full table spread and waist-up): she leans forward excitedly holding up chopsticks or a spoon about to taste the freshly served dish, eyes smiling happily at the food rather than staring blankly at camera",
                "CANDID CAFE TABLE LOW-GAZE SHOT (medium framing): sitting casually by a restaurant window using a straw to sip a warm drink or teacup, looking down thoughtfully at the dishes on the wooden table",
                "PLAYFUL INTERACTIVE DINING PHOTO (medium waist-up): lifting a small bowl or local delicacy slightly toward the camera to show it off with a bright grin",
                "SIDE-THREE-QUARTER WINDOW SEAT SHOT (waist-to-knees visible): lounging sideways against a diner booth backrest resting her chin in her palm looking out the window while warm steaming dishes sit on the table",
            ]
        else:
            pool = [
                "WIDE FULL-BODY PHOTOGRAPH from head to shoes (the woman occupies ~40% of the vertical frame, full legs and sneakers clearly visible): walking briskly across a wide sunlit pavement carrying a canvas tote bag, eyes looking naturally ahead down the street rather than staring at the camera",
                "LOW-ANGLE FULL-BODY CANDID PHOTOGRAPH (head to shoes visible, ~45% of frame): crouching playfully down beside a street curb or flower planter gently reaching a hand toward a street cat or blooming flowers, looking down with a genuine soft smile",
                "THREE-QUARTER TO FULL-BODY PLAYFUL STREET PHOTO (head to mid-calf visible, zoomed out): pausing mid-step on the sidewalk making a cute two-finger peace sign near her cheek with a cheerful bright grin toward camera",
                "MEDIUM-WIDE PURE SIDE-PROFILE SCENIC SHOT (waist-to-knees visible): standing sideways leaning both forearms on a riverside or street railing, turning her face in clear side profile gazing peacefully out at the distant scenery and sky (eyes NOT looking at camera)",
                "WIDE SEATED FULL-BODY PHOTOGRAPH from head to shoes (~45% of frame): sitting relaxed on a wooden park bench or stone cafe steps with legs casually angled, looking down at her smartphone in both hands",
                "FULL-LENGTH MIRROR OUTFIT SELFIE inside a stylish cafe corner or glass shopfront doorway, showing her complete outfit from head to shoes in the mirror as she holds her smartphone at chest level",
                "CANDID MEDIUM WAIST-UP SUNLIGHT SHOT (zoomed out to waist): raising one hand casually above her brow to shield her eyes from warm sunlight, laughing candidly with shoulders angled naturally",
                "WIDE FULL-BODY LEANING STREET SHOT (head to shoes, ~40% of frame): leaning comfortably with one shoulder against a brick wall or lamppost, hands tucked into coat pockets with one foot crossed over the other looking casually down the street",
                "LIVELY MEDIUM INTERACTIVE WALKING PHOTO (waist-up, slight wide angle): holding out a freshly bought street snack or warm cup of roasted milk tea toward the viewer as if sharing, playful candid expression",
            ]
            if mode_str == "cycle":
                pool.append("WIDE FULL-BODY STREET PHOTO (head to shoes, ~45% of frame): standing casually beside a parked city bicycle with one hand on the handlebar and one foot resting forward, looking warmly down the street")
            elif mode_str == "drive":
                pool.append("MEDIUM PASSENGER-SEAT LIFESTYLE PHOTO: leaning one elbow against the open car window resting her chin on her hand looking out at passing city lights and street trees")

        key = phase if phase in ("sleep", "breakfast", "lunch", "afternoon_tea", "dinner") else "explore"
        with self._pose_lock:
            used = self._pose_history.get(key, [])
            avail = [i for i in range(len(pool)) if i not in used]
            if not avail:
                used = used[-1:] if len(pool) > 1 else []
                avail = [i for i in range(len(pool)) if i not in used]
            pick = random.choice(avail)
            used = (used + [pick])[-max(1, min(6, len(pool) - 1)):]
            self._pose_history[key] = used
        return pool[pick]
