"""Deterministic typing commands shared by QQ and Matrix."""
from __future__ import annotations

import asyncio
import re

_ARTICLE = re.compile(r"(文来|发文|爆表|爆虐|淼|水|易|普|难|虐)([0-9]*)")
_SINGLE = re.compile(
    r"(前1500|[前中后黄玄地天王皇帝]500)([0-9]*)([顺乱]?)"
    r"(?:击([0-9]+(?:\.[0-9]+)?))?(?:准([0-9]+(?:\.[0-9]+)?))?"
)
_SCORE = re.compile(r"第\s*[A-Za-z0-9_-]{1,24}\s*段[\s\S]{0,240}?(?:速度|速)\s*[:：]?\s*[0-9]")
_CONTESTS = (
    ("HB", "虎杯"), ("100000", "锦标赛"), ("99999", "极速杯"),
    ("100004", "极速联赛"), ("555", "555"),
)
_GROUP_CONTESTS = ("776227233", "1021522088", "151040026", "201323122", "391047371", "488748631")
_ALIASES = (*_CONTESTS, ("777", "晴分身"), ("777", "777"), ("666", "666"),
            ("groupmatch", "groupmatch"), ("999", "赛文"), ("999", "寒文"))


def is_typing_score(text: str) -> bool:
    return bool(_SCORE.search(text))


def _number(digits: str, default: int) -> int:
    if not digits:
        return default
    digits = digits.lstrip("0")
    return int(digits[:5] or "0")


def typing_quick_command(text: str, *, addressed: bool = False) -> dict | None:
    if is_typing_score(text):
        return {"action": "library_score", "text": text}
    text = text.strip().casefold()
    called = re.match(r"^@?fm(?:bot)?(?=$|[\s,，:：]|[^\x00-\x7f])", text)
    if called:
        addressed = True
        text = text[called.end():].lstrip(" ,，:：\t")
    compact = re.sub(r"\s+", "", text)
    if compact in ("jb", "jsb", "hb") and addressed:
        return {"action": "rank_table_image", "query": {"jb": "100000", "jsb": "99999", "hb": "HB"}[compact], "live": True}
    if compact == "555":
        return {"action": "ai_contest_text"}
    if compact == "文库":
        return {"action": "library_stats"}
    if compact in ("续", "续发", "续段"):
        return {"action": "library_continue_same"}
    if compact == "停止发文" or (compact == "停" and addressed):
        return {"action": "library_stop"}
    match = _SINGLE.fullmatch(compact)
    if match:
        name, digits, order, key, acc = match.groups()
        length = max(1, _number(digits, 100))
        if length > 1400:
            return {"error": "单次发文最多 1400 字。"}
        return {"action": "library_single_start", "name": name, "length": length,
                "order": order or "乱", "key_req": float(key or 0), "acc_req": float(acc or 0)}
    match = _ARTICLE.fullmatch(compact)
    if match:
        prefix, digits = match.groups()
        length = max(1, _number(digits, 0)) if digits else 0
        if length > 1400:
            return {"error": "单次发文最多 1400 字。"}
        difficulty = {"文来": "", "发文": "", "爆表": "虐", "爆虐": "虐"}.get(prefix, prefix)
        return {"action": "library_start", "difficulty": difficulty, "length": length}

    if compact in ("全部排行榜", "全部榜", "所有排行榜", "所有榜"):
        return {"action": "all_ranks"}
    contest = next((key for key, alias in _ALIASES if alias in compact), "")
    short_request = re.fullmatch(
        r"(?:虎杯|锦标赛|极速杯|极速联赛|群赛文|555|666|777|晴分身|groupmatch)?"
        r"(?:谁最快|前三|前十|排行榜|成绩曲线)", compact,
    )
    if not addressed and not short_request:
        return None
    days_match = re.search(r"(?:近|最近|过去)([0-9]+)(天|日|周|个月|月)", compact)
    days = 0
    if days_match:
        number, unit = days_match.groups()
        days = min(3660, _number(number, 30) * {"周": 7, "月": 30, "个月": 30}.get(unit, 1))
    if any(word in compact for word in ("曲线", "走势", "折线", "趋势")):
        if any(word in compact for word in ("为什么", "怎么", "多少", "吗", "?", "？", "明天", "后天", "下周", "未来")):
            return None
        if contest or "成绩" in compact:
            return {"action": "contest_chart_image", "query": contest or "all", "days": days or 30,
                    "mode": "trend", "self": "我的" in compact}
    if any(word in compact for word in ("谁最快", "谁第一", "前几", "前三", "前十", "排名", "排行", "榜")):
        if contest or compact in ("谁最快", "前三", "前十"):
            return {"action": "rank_table_image", "query": contest or "999", "days": days,
                    "limit": 3 if "前三" in compact else 10 if "前十" in compact else 12}
    return None


async def dispatch_typing_quick(tools, command: dict, ctx: dict, send, recall=None) -> None:
    """Send a command response and acknowledge only successfully delivered segments."""
    if "error" in command:
        await send(command["error"])
        return

    async def execute(args):
        return await asyncio.to_thread(tools.execute, "typing_domain", args, ctx)

    async def send_result(result):
        if result.get("status") == "segment":
            message_id = await send(result["message"])
            if message_id and result.get("session_id"):
                try:
                    await asyncio.to_thread(tools.acknowledge_library_message, result["session_id"], message_id)
                except (OSError, ValueError) as exc:
                    print(f"[fmbot-typing] delivery acknowledgement failed chat={ctx['chat_id']}: {exc}", flush=True)
        elif result.get("ok") is False:
            await send(f"发文失败：{result.get('error') or '文库服务异常'}")
        elif result.get("message"):
            await send(result["message"])

    async def rank(args):
        result = await execute(args)
        if not result.get("ok"):
            if args["action"] == "rank_table_image" and not result.get("disabled"):
                fallback = await execute({**args, "action": "contest_top"})
                if fallback.get("message"):
                    await send(fallback["message"])
                    return
            await send(result.get("error") or "图表发送失败，请稍后再试。")

    act = command["action"]
    if act == "all_ranks":
        boards = [(key, "") for key, _ in _CONTESTS] + [("999", gid) for gid in _GROUP_CONTESTS]
        failures = 0
        for key, gid in boards:
            result = await execute({"action": "rank_table_image", "query": key, "rank_group_id": gid, "limit": 50})
            if result.get("disabled"):
                await send(result["error"])
                return
            failures += not result.get("ok")
        if failures:
            await send(f"全部排行榜中有 {failures} 张发送失败。")
        return
    if act in ("rank_table_image", "contest_chart_image"):
        args = dict(command)
        if args.pop("self", False):
            args["user"] = ctx["sender_id"]
        await rank(args)
        return
    if act == "library_score":
        archive = await execute({"action": "typing_score_archive", "text": command["text"]})
        if archive.get("ok") is False:
            await send("成绩收录失败，请稍后再试。")
        result = await execute(command)
        if result.get("status") == "segment":
            await send_result(result)
        elif result.get("ok") is False:
            await send_result(result)
        if archive.get("ai_contest_archived"):
            await rank({"action": "rank_table_image", "query": "555", "score_feedback": True})
        return

    result = await execute(command)
    if act == "ai_contest_text" and result.get("ok"):
        contest = result.get("text")
        if isinstance(contest, dict) and contest.get("body"):
            body = contest["body"]
            await send(f"[FM/AI赛文·{contest.get('difficulty') or '普'}] 《{contest.get('title') or 'AI赛文'}》 "
                       f"[字数{len(body)}]\n{body}\n-----第555段 {contest.get('competition_date') or ''}-FM赛文")
        else:
            await send("今天的 AI 赛文还没生成，直接告诉 FM 想要什么风格，我现在写。")
    elif act == "library_stats" and result.get("ok") is not False:
        categories = result.get("categories") or {}
        await send(f"FM 文库当前共有 {result.get('texts', 0)} 份文本，其中普通文本 {categories.get('fm_texts', 0)} 份、"
                   f"单字库 {categories.get('fm_single_chars', 0)} 份、爆表文 {categories.get('fm_baobiao_texts', 0)} 份。")
    elif act == "library_stop" and result.get("status") == "stopped" and result.get("last_message_id") and recall:
        message_id = str(result["last_message_id"])
        if await recall(message_id):
            await execute({"action": "library_mark_recalled", "message_id": message_id})
            await send("发文已停止，最近一段也已撤回。")
        else:
            await send("发文已停止，但最近一段撤回失败。")
    else:
        await send_result(result)
