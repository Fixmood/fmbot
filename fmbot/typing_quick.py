"""Deterministic typing commands shared by QQ and Matrix."""
from __future__ import annotations

import asyncio
import json
import re
import time
from datetime import date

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
_GROUP_NAMES = {
    "776227233": ("梦幻打字阁",), "1021522088": ("五笔修炼基地",), "151040026": ("帝隆",),
    "201323122": ("仓颉之友", "倉頡之友"), "391047371": ("092五笔",), "488748631": ("小鹤进修班",),
}
_GROUP_CONTESTS = tuple(_GROUP_NAMES)
_ALIASES = (*_CONTESTS, ("777", "晴分身"), ("777", "777"), ("666", "666"),
            ("groupmatch", "groupmatch"), ("999", "赛文"), ("999", "寒文"))


CONTINUE_EXPLAIN = (
    "自动续段只认喊文的那个人发的成绩：谁喊的文，谁打完发成绩才会自动发下一段；"
    "别人打的成绩不会触发。想接着打，让喊文的人喊「FM 下」或「fm续段」，"
    "或者自己重新喊一段、自己打完发成绩就能自动续了。"
)
_CONTINUE_ASK = re.compile(
    r"(?:不自动|没自动|不会自动|怎么不|为什么不|为啥不|咋不)[^，。！？!?]{0,6}(?:发(?:文|段|下一段|了|呢|吗|$)|续(?:段|发|了|呢|吗|$))"
    r"|自动(?:发|续)(?:吗|么|的吗)"
    r"|(?:不续发|没续发|不续段|没续段|不发下一段|没发下一段)"
)


def continue_explain_request(text: str) -> bool:
    return bool(_CONTINUE_ASK.search(re.sub(r"\s+", "", text or "")))


def is_typing_score(text: str) -> bool:
    return bool(_SCORE.search(text))


def _number(digits: str, default: int) -> int:
    if not digits:
        return default
    digits = digits.lstrip("0")
    return int(digits[:5] or "0")


def novel_quick_command(text: str, addressed: bool) -> dict | None:
    compact = re.sub(r"\s+", "", text)
    start = re.fullmatch(
        r"(?:打(?:番茄)?小说|(?:番茄)?小说(?:开始|开读|选书)|番茄(?:开读|选书))"
        r"\s*[：:]?\s*(?:《([^》]+)》|([^《》]+?))"
        r"(?:\s*(?:从)?第\s*(\d+)\s*章)?(?:\s*(?:每段)?\s*(\d+)\s*字)?", text,
    )
    if not start and addressed:
        start = re.fullmatch(r"打\s*《([^》]+)》()(?:(?:从)?第\s*(\d+)\s*章)?(?:\s*(\d+)\s*字)?", text)
    if start:
        quoted, name, chapter, length = start.groups()
        args = {"action": "novel_start", "book": (quoted or name).strip()}
        if chapter:
            args["chapter"] = _number(chapter, 1)
        if length:
            args["length"] = _number(length, 300)
        if args.get("chapter", 1) < 1 or not 1 <= args.get("length", 300) <= 1400:
            return {"error": "章节从 1 开始，每段可发 1–1400 字。"}
        return args
    search = re.fullmatch(r"(?:番茄|小说)(?:找书|搜书|搜索)(?:[：:\s]+)?(.+)", text)
    if search:
        return {"action": "novel_search", "book": search[1].strip()}

    explicit = bool(re.match(r"^(?:番茄(?:小说)?|小说)", compact))
    if explicit:
        compact = re.sub(r"^(?:番茄(?:小说)?|小说)[：:]?", "", compact)
    if not (explicit or addressed):
        return None
    jump = re.fullmatch(r"(?:跳(?:到|转到|转)?|到)第?(\d+)章", compact)
    if jump:
        chapter = _number(jump[1], 1)
        return {"action": "novel_jump", "chapter": chapter} if chapter else {"error": "章节从 1 开始。"}
    stats = re.fullmatch(r"(?:《([^》]+)》)?(?:统计|成绩统计|成绩|(?:这本书)?均速(?:多少)?)", compact)
    if stats and (explicit or stats[1] or "这本书" in compact):
        return {"action": "novel_stats", **({"book": stats[1]} if stats[1] else {})}
    if compact in ("书单", "书架", "选书", "有哪些书", "有什么书", "有哪些小说") or (explicit and not compact):
        return {"action": "novel_books"}
    if compact in ("续读", "继续", "继续发", "继续小说") or (explicit and compact in ("续", "续发", "续段")):
        return {"action": "novel_continue"}
    if compact in ("下一章", "下章"):
        return {"action": "novel_next"}
    if compact in ("从头发", "从开头发", "重发本章", "重新开始本章", "重新开始这一章"):
        return {"action": "novel_continue", "restart": True}
    if explicit and compact in ("停止", "停", "停发"):
        return {"action": "novel_stop"}
    if compact in ("我打到哪了", "打到哪了", "我读到哪了", "读到哪了") or (explicit and compact == "进度"):
        return {"action": "novel_progress"}
    return None


def novel_message_key(ctx: dict) -> str:
    source = "matrix" if ctx.get("source") in ("matrix", "mx") else "qq"
    scope = "room" if source == "matrix" else ctx.get("chat_kind", "private")
    return "typing:novel:last:" + json.dumps([source, scope, ctx["chat_id"], ctx["sender_id"]], ensure_ascii=False)


def typing_quick_command(text: str, *, addressed: bool = False) -> dict | None:
    if is_typing_score(text):
        return {"action": "library_score", "text": text}
    text = text.strip()
    called = re.match(r"^@?fm(?:bot)?(?=$|[\s,，:：]|[^\x00-\x7f])", text, re.IGNORECASE)
    if called:
        addressed = True
        text = text[called.end():].lstrip(" ,，:：\t")
    novel = novel_quick_command(text, addressed)
    if novel is not None:
        return novel
    compact = re.sub(r"\s+", "", text).casefold()
    if compact in ("jb", "jsb", "hb") and addressed:
        return {"action": "rank_table_image", "query": {"jb": "100000", "jsb": "99999", "hb": "HB"}[compact], "live": True}
    if compact == "555":
        return {"action": "ai_contest_text"}
    if compact == "文库":
        return {"action": "library_stats"}
    if compact in ("续", "续发", "续段") or (addressed and compact in ("下", "下段", "下一段")):
        return {"action": "library_continue_same"}
    if continue_explain_request(compact):
        return {"action": "library_continue_explain"}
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
    group = next((gid for gid, names in _GROUP_NAMES.items() if gid in compact or any(n in compact for n in names)), "")
    contest = next((key for key, alias in _ALIASES if alias in compact), "") or ("999" if group else "")
    dated = re.search(r"(?<![0-9])([0-9]{4})[-年]([0-9]{1,2})[-月]([0-9]{1,2})(?:日)?(?![0-9])", text)
    if dated:
        try:
            contest_date = date(*map(int, dated.groups())).isoformat()
        except ValueError:
            return {"error": "这个日期无效，请用 YYYY-MM-DD。"} if addressed else None
    else:
        contest_date = ""
    if contest == "555" and contest_date and "排行榜" not in compact and "榜" not in compact:
        if addressed and re.fullmatch(r"(?:查|发|来)?[0-9年月日-]+的?555(?:赛文)?", compact):
            return {"action": "ai_contest_text", "date": contest_date}
    selectors = {"group": group} if group else {}

    short_request = re.fullmatch(
        r"(?:虎杯|锦标赛|极速杯|极速联赛|群赛文|555|666|777|晴分身|groupmatch)?"
        r"(?:谁最快|前三|前十|排行榜|成绩曲线)", compact,
    )
    dated_rank = bool(dated and contest and "排行榜" in compact)
    named_group_rank = bool(group and re.search(r"(?:谁最快|前三|前十|排行榜)$", compact))
    if not addressed and not (short_request or dated_rank or named_group_rank):
        return None
    days_match = re.search(r"(?:近|最近|过去)([0-9]+)(天|日|周|个月|月)", compact)
    days = 0
    if days_match:
        number, unit = days_match.groups()
        days = min(3660, _number(number, 30) * {"周": 7, "月": 30, "个月": 30}.get(unit, 1))
    if any(word in compact for word in ("曲线", "走势", "折线", "趋势")):
        if any(word in compact for word in ("为什么", "怎么", "多少", "吗", "?", "？", "明天", "后天", "下周", "未来")):
            return None
        if contest_date or any(word in compact for word in ("最好", "平均")):
            return None
        selected_user = re.search(r"(?:qq[号:]?|选手[：:]?)\s*(\d{5,})", compact)
        named_user = re.search(r"[「『“](.+?)[」』”]的", compact)
        if selected_user or named_user:
            selectors["user"] = (selected_user or named_user)[1]
        elif "的" in compact and "我的" not in compact and not group:
            return None
        if any(word in compact for word in ("键准", "准确率")):
            selectors["metric"] = "accuracy"
        elif "击键" in compact:
            selectors["metric"] = "keystrokes"
        if contest or "成绩" in compact:
            return {"action": "contest_chart_image", "query": contest or "all", "days": days or 30,
                    "mode": "trend", "self": "我的" in compact and "user" not in selectors, **selectors}
    if any(word in compact for word in ("谁最快", "谁第一", "前几", "前三", "前十", "排名", "排行", "榜")):
        if contest or compact in ("谁最快", "前三", "前十"):
            return {"action": "rank_table_image", "query": contest or "999", "days": days, **selectors,
                    **({"date": contest_date} if contest_date else {}),
                    "limit": 3 if "前三" in compact else 10 if "前十" in compact else 12}
    return None


def ai_contest_message(contest):
    if not isinstance(contest, dict) or not contest.get("body"):
        return ""
    body = contest["body"]
    return (f"[FM/AI赛文·{contest.get('difficulty') or '普'}] 《{contest.get('title') or 'AI赛文'}》 "
            f"[字数{len(body)}]\n{body}\n-----第555段 {contest.get('competition_date') or contest.get('date') or ''}-FM赛文")


async def deliver_typing_result(tools, action, result, ctx, send, recall, mark_recalled, defer_ack=False):
    """Apply the transport side of domain operations after the backend accepts them."""
    recalled, failures = [], []
    candidates = result.get("message_ids", []) if action == "library_recall_recent" else [
        result.get("recall_message_id") or
        (result.get("last_message_id") if result.get("status") == "stopped" else None),
    ]
    for candidate in dict.fromkeys(filter(None, candidates or [])):
        message_id = str(candidate)
        if recall and await recall(message_id):
            recalled.append(message_id)
        else:
            failures.append(message_id)
    if result.get("novel") and recalled:
        tools.store.set_kv(novel_message_key(ctx), "")
    mark_ok = not recalled or result.get("novel") or (await mark_recalled(recalled)).get("ok") is not False

    message = ai_contest_message(result.get("text")) if action in ("ai_contest_text", "ai_contest_publish") else result.get("message", "")
    if action == "library_recall_recent":
        message = f"已撤回 {len(recalled)} 条发文。" + (f"另有 {len(failures)} 条撤回失败。" if failures else "")
    elif result.get("status") == "stopped" and (recalled or failures):
        message = (message or "发文已停止").rstrip("。") + ("，最近一段也已撤回。" if recalled else "，但最近一段撤回失败。")
    elif (action == "library_continue_previous" or result.get("restarted")) and failures:
        message = "刚才那段未能撤回。\n" + message

    answer = {"status": result.get("status"), "recalled": recalled, "recall_failures": failures}
    if not message:
        return {**answer, "ok": False, "error": "领域服务未返回可发送内容"}
    mid = await send(message)
    if not mid:
        return {**answer, "ok": False, "error": "平台未确认消息发送成功"}
    answer.update(message_id=mid, ok=not failures and mark_ok)
    if not mark_ok:
        answer["error"] = "消息已撤回，但领域服务未登记撤回结果"
    if result.get("status") == "segment" and result.get("session_id") and defer_ack:
        # Registered after the per-group lock is released (audit): the
        # ack HTTP round-trip must not block a manual continuation.
        answer["pending_ack"] = (result["session_id"], mid)
    elif result.get("status") == "segment" and result.get("session_id"):
        try:
            ack = await asyncio.to_thread(tools.acknowledge_library_message, result["session_id"], mid)
            if isinstance(ack, dict) and ack.get("stored") is False:
                raise ValueError("领域服务未登记消息")
        except (OSError, ValueError) as exc:
            print(f"[fmbot-typing] delivery acknowledgement failed chat={ctx['chat_id']}: {exc}", flush=True)
            answer.update(ok=False, error="消息已发出，但领域服务未登记消息 ID")
    if result.get("novel") and result.get("status") == "segment":
        tools.store.set_kv(novel_message_key(ctx), mid)
    return answer


async def dispatch_typing_quick(tools, command: dict, ctx: dict, send, recall=None, forward=None) -> None:
    """Serialize session updates with model-triggered operations in the same conversation."""
    action = command.get("action", "")
    changes_session = (action.startswith("library_") and action != "library_stats") or action in (
        "novel_start", "novel_continue", "novel_next", "novel_jump", "novel_stop",
    )
    post = []
    if ctx.get("conv_key") and changes_session:
        started = time.monotonic()
        async with tools.store.group_run(ctx["conv_key"]):
            post = await _dispatch_typing_quick(tools, command, ctx, send, recall, forward) or []
        if action == "library_score":
            print(f"[fmbot-typing-timing] score lock_ms={int((time.monotonic()-started)*1000)} "
                  f"chat={ctx.get('chat_id')}", flush=True)
    else:
        post = await _dispatch_typing_quick(tools, command, ctx, send, recall, forward) or []
    # Ack registration, score-archive completion and the 555 rank image
    # run here, outside group_run, so a manual 续段 is never queued
    # behind them.
    async def run_step(step):
        try:
            await step()
        except Exception as exc:
            print(f"[fmbot-typing] post-lock step failed chat={ctx.get('chat_id')}: {exc}", flush=True)

    if post:
        await asyncio.gather(*(run_step(step) for step in post))


async def _dispatch_typing_quick(tools, command: dict, ctx: dict, send, recall, forward):
    """Send a command response; return post-lock steps (ack/archive/rank)."""
    post = []
    if "error" in command:
        await send(command["error"])
        return post

    async def execute(args):
        if args["action"].startswith("novel_"):
            return await asyncio.to_thread(tools.execute, "fanqie_reading", {**args, "action": args["action"][6:]}, ctx)
        return await asyncio.to_thread(tools.execute, "typing_domain", args, ctx)

    async def mark_recalled(ids):
        return await execute({"action": "library_mark_recalled", "message_ids": ids})

    async def send_result(result, action=""):
        if result.get("disabled"):
            await send(result.get("message") or "当前会话未开启此功能。")
        elif result.get("ok") is False:
            # Fixed wording only: raw backend/exception text never
            # reaches the group (2026-12-10 audit).
            await send("发文失败，请稍后再试。")
        elif forward and action == "novel_books" and result.get("book_lines") and await forward(
            [(line, "") for line in result["book_lines"]]
        ):
            return
        else:
            answer = await deliver_typing_result(
                tools, action, result, ctx, send, recall, mark_recalled, defer_ack=True)
            pending = answer.get("pending_ack") if isinstance(answer, dict) else None
            if pending:
                session_id, mid = pending

                async def do_ack(session_id=session_id, mid=mid):
                    ack_started = time.monotonic()
                    try:
                        ack = await asyncio.to_thread(
                            tools.acknowledge_library_message, session_id, mid)
                        if isinstance(ack, dict) and ack.get("stored") is False:
                            raise ValueError("领域服务未登记消息")
                    except (OSError, ValueError) as exc:
                        print(f"[fmbot-typing] delivery acknowledgement failed "
                              f"chat={ctx['chat_id']}: {exc}", flush=True)
                    print(f"[fmbot-typing-timing] ack_ms={int((time.monotonic()-ack_started)*1000)} "
                          f"chat={ctx.get('chat_id')}", flush=True)

                post.append(do_ack)

    async def rank(args):
        result = await execute(args)
        if not result.get("ok"):
            if args["action"] == "rank_table_image" and not result.get("disabled") and not args.get("date"):
                fallback = await execute({**args, "action": "contest_top"})
                if fallback.get("message"):
                    await send(fallback["message"])
                    return
            await send("图表发送失败，请稍后再试。")

    act = command["action"]
    if act == "library_continue_explain":
        await send(CONTINUE_EXPLAIN)
        return post
    if act == "all_ranks":
        boards = [(key, "", title) for key, title in _CONTESTS] + [
            ("999", gid, _GROUP_NAMES[gid][0] + "群赛文") for gid in _GROUP_CONTESTS
        ]
        failures, nodes = 0, []
        for key, gid, title in boards:
            args = {"action": "rank_table_image", "query": key, "rank_group_id": gid, "limit": 50}
            if forward:
                args["forward_image"] = True
            result = await execute(args)
            if result.get("disabled"):
                await send(result.get("message") or "当前会话未开启此功能。")
                return post
            if forward and result.get("image_url"):
                nodes.append((title + "排行榜", result["image_url"]))
            elif forward or not result.get("ok"):
                failures += 1
        if nodes and not await forward(nodes):
            await send("全部排行榜合并转发失败，请稍后再试。")
            return
        if failures:
            await send(f"全部排行榜中有 {failures} 张发送失败。")
        return post
    if act in ("rank_table_image", "contest_chart_image"):
        args = dict(command)
        if args.pop("self", False):
            args["user"] = ctx["sender_id"]
        await rank(args)
        return post
    if act == "library_score":
        started = time.monotonic()
        # Archive runs concurrently with the score->next-segment call and
        # is awaited after the group lock is released; it is never
        # dropped, and the 555 rank image waits for it so the just
        # archived score is included.
        archive_task = asyncio.create_task(
            execute({"action": "typing_score_archive", "text": command["text"]}))
        result = await execute(command)
        score_ms = int((time.monotonic() - started) * 1000)
        if result.get("status") == "segment":
            await send_result(result)
        elif result.get("ok") is False:
            await send_result(result)
        print(f"[fmbot-typing-timing] score_ms={score_ms} "
              f"send_done_ms={int((time.monotonic()-started)*1000)} chat={ctx.get('chat_id')}",
              flush=True)

        async def finish_archive(archive_task=archive_task):
            archive_started = time.monotonic()
            archive = await archive_task
            print(f"[fmbot-typing-timing] archive_wait_ms="
                  f"{int((time.monotonic()-archive_started)*1000)} chat={ctx.get('chat_id')}",
                  flush=True)
            if archive.get("ok") is False:
                await send("成绩收录失败，请稍后再试。")
            if archive.get("ai_contest_archived"):
                rank_started = time.monotonic()
                await rank({"action": "rank_table_image", "query": "555", "score_feedback": True})
                print(f"[fmbot-typing-timing] rank555_ms="
                      f"{int((time.monotonic()-rank_started)*1000)} chat={ctx.get('chat_id')}",
                      flush=True)

        post.append(finish_archive)
        return post

    result = await execute(command)
    if act == "ai_contest_text" and result.get("ok") and not ai_contest_message(result.get("text")):
        if command.get("date"):
            await send(f"{command['date']} 没有已保存的 AI 赛文。")
        else:
            await send("今天的 AI 赛文还没生成，直接告诉 FM 想要什么风格，我现在写。")
    elif act == "library_stats" and result.get("ok") is not False:
        categories = result.get("categories") or {}
        await send(f"FM 文库当前共有 {result.get('texts', 0)} 份文本，其中普通文本 {categories.get('fm_texts', 0)} 份、"
                   f"单字库 {categories.get('fm_single_chars', 0)} 份、爆表文 {categories.get('fm_baobiao_texts', 0)} 份。")
    else:
        await send_result(result, act)
    return post
