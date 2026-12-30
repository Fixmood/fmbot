"""Parallel multi-lane research for FM (2026-12-29, owner-approved).

When a user question needs looking things up, the main lane (Gemini) runs
exactly as before, while a side lane (apifuli GPT, free) researches the same
question in a background thread with only web_search/web_browse tools.
Side-lane findings are injected into the main conversation for synthesis
and cross-validation, so total wait is roughly max(main, side) instead of
serial search rounds adding up.

Failure policy: any side-lane error/timeout degrades silently to the old
single-lane behaviour. Ordinary chat never triggers the side lane.
Kill switch: FM_PARALLEL_RESEARCH=0.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time

# 查资料类触发：明确要搜/查/实时信息/外部动态。普通闲聊不触发。
_RESEARCH_RE = re.compile(
    r"搜(?:一下|索|搜)?|查(?:一下|查|询)|上网|联网|网页|https?://"
    r"|最新|新闻|热搜|推文|twitter|reddit|社区|评论区|吐槽"
    r"|发生了什么|怎么回事|为什么(?:没|不|会|还)|是不是(?:出|停|关|没)"
    r"|价格|股价|汇率|油价|天气|气温|下雨"
    r"|发布了?|更新了?|新版本|官网|文档|公告|重置|额度|限额"
    r"|谁说|真的吗|是真的|核实|验证一下|看看.*(?:说|消息|动态)",
    re.IGNORECASE,
)
# 明确不是查资料：发文/榜单/存图/点赞/语音/生图/后台等本地功能
_LOCAL_RE = re.compile(
    r"发文|文来|赛文|排行榜|成绩|存图|点赞|赞我|语音|画(?:一|个|张)|生图"
    r"|后台|群日报|梦|说说|复读|撤回|提醒我|定时",
)
_SIDE_TOOLS = {"web_search", "web_browse"}
_SIDE_TOTAL_TIMEOUT_S = 70.0
_SIDE_LLM_TIMEOUT_S = 35.0
_SIDE_MAX_ROUNDS = 2


def should_parallel_research(user_text: str, *, has_images: bool = False,
                             model_profile=None) -> bool:
    if os.environ.get("FM_PARALLEL_RESEARCH", "1") == "0":
        return False
    if has_images or model_profile is not None:
        return False
    txt = (user_text or "").strip()
    if len(txt) < 4:
        return False
    if _LOCAL_RE.search(txt) and not re.search(r"搜|查|最新|新闻|推文", txt):
        return False
    return bool(_RESEARCH_RE.search(txt))


class SideLane:
    """Background apifuli research lane; collect() never raises."""

    def __init__(self, llm, tools, user_text: str, ctx: dict):
        self._llm = llm
        self._tools = tools
        self._user_text = user_text
        self._ctx = ctx
        self._done = threading.Event()
        self.result: dict = {"ok": False, "findings": "", "error": "not started",
                             "duration_ms": 0, "rounds": 0, "provider": ""}
        self._thread = threading.Thread(target=self._run, daemon=True,
                                        name="fm-parallel-research")

    def start(self) -> None:
        self._thread.start()

    def ready(self) -> bool:
        return self._done.is_set()

    def collect(self, wait_s: float = 0.0) -> dict:
        if wait_s > 0:
            self._done.wait(timeout=wait_s)
        return self.result

    def _run(self) -> None:
        t0 = time.monotonic()
        try:
            self.result = self._research(t0)
        except Exception as exc:  # degrade to single lane
            self.result = {"ok": False, "findings": "", "error": str(exc)[:200],
                           "duration_ms": int((time.monotonic() - t0) * 1000),
                           "rounds": 0, "provider": ""}
        finally:
            self._done.set()

    def _research(self, t0: float) -> dict:
        from .llm import apifuli_settings

        _key, model = apifuli_settings(getattr(self._llm, "cfg", None),
                                       getattr(self._llm, "vault", None))
        if not _key:
            return {"ok": False, "findings": "", "error": "apifuli not configured",
                    "duration_ms": 0, "rounds": 0, "provider": ""}
        profile = {"provider": "apifuli",
                   "model": model or "gpt-6.3-astra", "effort": "low"}
        schemas = [s for s in self._tools.openai_schemas(is_owner=False)
                   if s.get("function", {}).get("name") in _SIDE_TOOLS]
        messages = [
            {"role": "system", "content": (
                "你是并行查资料的副路研究员。用 web_search/web_browse 查下面这个问题，"
                "中文源和英文源都照顾到：第一轮就同时发多个 web_search（中文关键词+英文关键词并行），"
                "最多查 2 轮，第二轮直接给出简洁的事实清单：每条事实附来源（站点/链接），"
                "查不到就明说查不到，不要编造。不要寒暄，不要下最终结论，"
                "只交事实和出处，供主路汇总交叉验证。")},
            {"role": "user", "content": "（今天是 " + time.strftime("%Y-%m-%d") + "）" + self._user_text[:2000]},
        ]
        rounds = 0
        provider = ""
        for _ in range(_SIDE_MAX_ROUNDS + 1):
            if time.monotonic() - t0 > _SIDE_TOTAL_TIMEOUT_S:
                return {"ok": False, "findings": "", "error": "side lane timeout",
                        "duration_ms": int((time.monotonic() - t0) * 1000),
                        "rounds": rounds, "provider": provider}
            resp = self._llm.chat(messages, tools=schemas or None, tier="smart",
                                  timeout_s=_SIDE_LLM_TIMEOUT_S, profile=profile)
            if not resp.get("ok"):
                return {"ok": False, "findings": "",
                        "error": str(resp.get("error") or "llm failed")[:200],
                        "duration_ms": int((time.monotonic() - t0) * 1000),
                        "rounds": rounds, "provider": provider}
            provider = str(resp.get("provider") or provider)
            content = str(resp.get("content") or "").strip()
            tool_calls = [tc for tc in (resp.get("tool_calls") or [])
                          if tc.get("name") in _SIDE_TOOLS]
            if not tool_calls:
                return {"ok": bool(content), "findings": content[:6000],
                        "error": "" if content else "empty findings",
                        "duration_ms": int((time.monotonic() - t0) * 1000),
                        "rounds": rounds, "provider": provider}
            rounds += 1
            messages.append({
                "role": "assistant", "content": content,
                "tool_calls": [{"id": tc["id"], "type": "function",
                                "function": {"name": tc["name"],
                                             "arguments": json.dumps(tc["arguments"], ensure_ascii=False)}}
                               for tc in tool_calls],
            })
            for tc in tool_calls:
                try:
                    tres = self._tools.execute(tc["name"], tc["arguments"],
                                               ctx=dict(self._ctx))
                except Exception as exc:
                    tres = {"ok": False, "error": str(exc)[:200]}
                messages.append({
                    "role": "tool", "tool_call_id": tc["id"], "name": tc["name"],
                    "content": json.dumps(tres, ensure_ascii=False, default=str)[:4000],
                })
        return {"ok": False, "findings": "", "error": "side lane rounds exhausted",
                "duration_ms": int((time.monotonic() - t0) * 1000),
                "rounds": rounds, "provider": provider}


def findings_message(result: dict) -> str:
    return (
        "【并行副路查到的资料】下面是另一路模型（GPT）同时联网查到的事实清单，"
        "供你汇总时交叉验证：和你查到的一致就放心用；不一致的地方以来源更可靠、"
        "更新的为准，并在回答里点明分歧；副路查错的直接忽略，不要照抄。\n"
        + str(result.get("findings") or "")[:6000]
    )
