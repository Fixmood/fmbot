"""Muse-style background Autonomy Loop: reviews goals, world state, and decides self-initiated actions."""
from __future__ import annotations

import time
from typing import Callable

from .config import BotConfig
from .react import ReactEngine
from .store import StateStore


class AutonomyEngine:
    def __init__(self, cfg: BotConfig, store: StateStore, react: ReactEngine, notify_cb: Callable[[str], None] | None = None):
        self.cfg = cfg
        self.store = store
        self.react = react
        self.notify_cb = notify_cb

    def tick(self, force: bool = False) -> dict:
        if not force and not self.cfg.autonomy_enabled:
            return {"ok": False, "skipped": True, "reason": "autonomy_disabled"}
        now = time.time()
        goals = self.store.list_goals("active")
        due_goals = [
            g for g in goals
            if force or (now - float(g.get("last_run_at") or 0.0) >= max(60, int(g.get("interval_min") or 60) * 60))
        ]
        if not due_goals and not force:
            return {"ok": True, "action": "idle", "reason": "no_due_goals"}

        goal_lines = "\n".join(
            f"- [{g['id']}] {g['title']}: {g['instruction']}" for g in (due_goals[:4] or goals[:4])
        ) or "暂无明确盯梢目标，可自由回顾一次世界位置或整理工作区笔记。"

        prompt = (
            "这是一次后台【自主意识心跳唤醒】。"
            "请你查看以下待推进/巡检的长期目标，自主规划并调用必要工具完成检查或进展更新。"
            "若一切平稳无需打扰主人，请在结尾简明汇报 `NO_NOTIFY`；若查到了值得立刻通知主人的新变化或已完成目标，请以 `NOTIFY:` 开头写出精炼汇报内容。\n"
            f"当前待检查目标：\n{goal_lines}"
        )
        res = self.react.run(
            prompt,
            conv_key="autonomy_loop",
            is_owner=True,
            source="autonomy",
            max_turns=8,
            tier="fast",
        )
        for g in due_goals:
            self.store.update_goal(g["id"], last_result=str(res.get("answer") or "")[:500], touched=True)

        ans = str(res.get("answer") or "").strip()
        notified = False
        if ans.startswith("NOTIFY:") and self.notify_cb:
            self.notify_cb(ans.removeprefix("NOTIFY:").strip())
            notified = True
        return {"ok": True, "action": "executed", "notified": notified, "trace_id": res.get("trace_id"), "answer": ans}
