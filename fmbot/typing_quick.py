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


# 今日赛文段号（群赛文 999、555、极速杯 99999、锦标赛 100000、
# 极速联赛 100004、虎杯 HB）：别人喊发的今日赛文只发这一篇，
# 打完发成绩不自动续文。成绩照常收录（555 还出榜图），
# 但不进文库/单字/小说的续段路径，免得段号撞上旧会话被续发。
_CONTEST_SEGMENTS = frozenset({"999", "555", "99999", "100000", "100004", "HB"})


def contest_score_segment(text: str) -> str:
    match = re.search(r"第\s*([A-Za-z0-9_-]{1,24})\s*段", text or "")
    segment = match.group(1).upper() if match else ""
    return segment if segment in _CONTEST_SEGMENTS else ""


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


_CHART_CONTEST_ALIASES = {
    "虎杯": "HB", "锦标赛": "100000", "极速杯": "99999", "极速联赛": "100004",
    "群赛文": "999", "555": "555", "666": "666", "777": "777",
    "晴分身": "777", "groupmatch": "groupmatch",
}
for _gid, _names in _GROUP_NAMES.items():
    for _name in _names:
        _CHART_CONTEST_ALIASES[_name] = "999"


def _clean_chart_target(raw: str) -> str:
    target = (raw or "").strip().strip(" ,，:：")
    target = re.sub(r"^(?:qq号?|选手)[：:]?", "", target, flags=re.IGNORECASE).strip()
    target = target.removeprefix("@").strip()
    if len(target) >= 2 and target[0] in "「『“《" and target[-1] in "」』”》":
        target = target[1:-1].strip()
    return target


def _explicit_chart_command(text: str, addressed: bool, mention_user_id: str = "") -> dict | None:
    """fm <名字>的<赛事>成绩曲线 [天数] / fm <赛事>成绩曲线 <名字|QQ号> [天数]。"""
    if not addressed:
        return None
    aliases = "|".join(re.escape(name) for name in sorted(_CHART_CONTEST_ALIASES, key=len, reverse=True))
    match = re.fullmatch(
        rf"(?:(?P<who>.+?)的)?(?P<contest>{aliases})?成绩曲线(?:\s+(?P<tail>.+?))?\s*",
        text.strip(), flags=re.IGNORECASE,
    )
    if not match:
        return None
    who = _clean_chart_target(match.group("who") or "")
    if who in ("我", "自己", "本人"):
        who = ""
    if who and (len(who) > 64 or any(word in who for word in ("为什么", "怎么", "多少", "吗", "?", "？", "明天", "后天", "下周", "未来"))):
        return None
    tail = (match.group("tail") or "").strip()
    days = 0
    target = who
    if tail:
        tokens = tail.split()
        last = tokens[-1]
        day_match = re.fullmatch(r"([0-9]{1,4})天?", last)
        if day_match and (len(tokens) > 1 or mention_user_id or target):
            days = min(3660, int(day_match[1]))
            tokens = tokens[:-1]
        elif day_match and len(last.rstrip("天")) <= 4 and not mention_user_id and not target:
            days = min(3660, int(day_match[1]))
            tokens = []
        if tokens:
            tail_target = _clean_chart_target(" ".join(tokens))
            if target and tail_target != target:
                return {"error": "一次只能查一个人的成绩曲线。"}
            target = tail_target
    if mention_user_id:
        if target and target != mention_user_id:
            return {"error": "一次只能查一个人的成绩曲线。"}
        target = mention_user_id
    if target and (len(target) > 64 or any(word in target for word in ("为什么", "怎么", "多少", "吗", "?", "？", "明天", "后天", "下周", "未来"))):
        return None
    contest_name = (match.group("contest") or "").casefold()
    query = _CHART_CONTEST_ALIASES.get(contest_name, "all") if contest_name else "all"
    command = {"action": "contest_chart_image", "query": query, "days": days,
               "mode": "trend", "self": not target}
    if target:
        command["user"] = target
    if mention_user_id:
        command["mention_user_id"] = mention_user_id
    # 群名赛事要带群号，否则领域层不知道查哪个群的 999。
    for gid, names in _GROUP_NAMES.items():
        if contest_name in names:
            command["group"] = gid
            break
    return command



# ── 自然语言查榜/曲线：模型只抽意图，服务端校验 ─────────────────────
# 模型给出的每个字段都必须能在用户原话里找到依据；对不上就回
# needs_clarification 让它先问清楚，绝不拿猜的赛事/人名出图。
_QUERY_CONTESTS = {
    "tiger": ("HB", "虎杯", ("虎杯", "hb")),
    "championship": ("100000", "锦标赛", ("锦标赛", "jbs", "jb")),
    "speed": ("99999", "极速杯", ("极速杯", "jsb")),
    "speed_league": ("100004", "极速联赛", ("极速联赛",)),
    "ai555": ("555", "555", ("555", "cj")),
    "group": ("999", "群赛文", ("群赛文", "赛文")),
    "all": ("all", "全部", ("全部", "所有", "全都")),
}
_QUERY_KINDS = ("rank", "chart", "double_rank", "all_ranks", "group_rank")
_CN_NUMBERS = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6,
               "七": 7, "八": 8, "九": 9, "十": 10, "半": 0}


def _clarify(question: str) -> dict:
    return {"ok": False, "needs_clarification": True, "question": question,
            "instruction": "把 question 原样问用户，不要猜、不要重试本工具、不要自己报排名或成绩。"}


def _days_supported(days: int, compact: str) -> bool:
    if days == 0:
        return True
    if re.search(rf"(?<!\d){days}(?!\d)", compact):
        return True
    for word, value in (("一周", 7), ("一星期", 7), ("两周", 14), ("两星期", 14),
                        ("半个月", 15), ("一个月", 30), ("一月", 30),
                        ("两个月", 60), ("三个月", 90), ("半年", 180), ("一年", 365)):
        if word in compact and days == value:
            return True
    match = re.search(r"([一二两三四五六七八九十]+)(天|周|星期|个月|月)", compact)
    if match:
        number = _CN_NUMBERS.get(match.group(1))
        if number:
            unit_days = {"天": 1, "周": 7, "星期": 7, "个月": 30, "月": 30}[match.group(2)]
            return days == number * unit_days
    return False


def validate_typing_query_intent(intent: dict, text: str, mention_ids=()) -> dict:
    """把模型抽的结构化意图校验成可执行命令；歧义返回 needs_clarification。"""
    intent = intent if isinstance(intent, dict) else {}
    kind = str(intent.get("kind") or "").strip()
    contest = str(intent.get("contest") or "").strip()
    person_type = str(intent.get("person_type") or "").strip()
    person_name = _clean_chart_target(str(intent.get("person_name") or ""))
    group_name = _clean_chart_target(str(intent.get("group_name") or ""))
    metric = str(intent.get("metric") or "speed").strip() or "speed"
    try:
        days = int(intent.get("days") or 0)
    except (TypeError, ValueError):
        return _clarify("要查最近多少天的？不说就是全部历史。")
    raw = text or ""
    compact = re.sub(r"\s+", "", raw).casefold()
    mentions = [str(m) for m in (mention_ids or ()) if str(m).isdecimal()]

    if kind not in _QUERY_KINDS:
        out = _clarify("你想查排行榜，还是查成绩曲线？")
        out["valid_kinds"] = list(_QUERY_KINDS)
        return out
    if days < 0 or days > 3660 or not _days_supported(days, compact):
        return _clarify("要查最近多少天的？比如近 7 天，不说就是全部历史。")
    if metric not in ("speed", "accuracy", "keystrokes"):
        out = _clarify("曲线看速度、准确率还是击键？")
        out["valid_metrics"] = ["speed", "accuracy", "keystrokes"]
        return out
    if metric == "accuracy" and not any(w in compact for w in ("准确率", "键准", "准率")):
        return _clarify("曲线看速度还是准确率？")
    if metric == "keystrokes" and "击键" not in compact:
        return _clarify("曲线看速度还是击键？")

    if kind == "double_rank":
        if not (("虎杯" in compact and "锦标赛" in compact)
                or any(w in compact for w in ("双榜", "两个榜", "两张榜", "两榜"))):
            return _clarify("双榜是虎杯加锦标赛这两张吗？")
        return {"action": "double_ranks", "queries": ["HB", "100000"], "live": True}
    if kind == "all_ranks":
        if not any(w in compact for w in ("全部", "所有", "全都", "全榜")):
            return _clarify("是要把全部赛事的排行榜都发出来吗？")
        return {"action": "all_ranks"}

    if kind == "group_rank":
        supported = "、".join(names[0] for names in _GROUP_NAMES.values())
        if group_name in ("", "current", "本群", "这个群", "我们群"):
            if not any(w in compact for w in ("本群", "这个群", "我们群", "群里", "群赛文", "赛文")):
                return _clarify(f"查哪个群的排行榜？跨群目前支持：{supported}；查当前群请说「本群排行榜」。")
            return {"action": "rank_table_image", "query": "999", "live": True, "limit": 40}
        gid = next((g for g, names in _GROUP_NAMES.items()
                    if group_name in names or group_name == g), "")
        if group_name.casefold() not in compact:
            return _clarify(f"没认出你要查哪个群的排行榜，目前跨群支持：{supported}；查当前群请说「本群排行榜」。")
        if not gid:
            return _clarify(f"「{group_name}」暂未接入公开群赛文排行榜，目前跨群仅支持：{supported}。")
        return {"action": "rank_table_image", "query": "999", "group": gid,
                "rank_group_id": gid, "live": True, "limit": 40}

    if contest not in _QUERY_CONTESTS:
        return _clarify("查哪个赛事的？虎杯、锦标赛、极速杯还是 555？")
    query, title, aliases = _QUERY_CONTESTS[contest]
    if contest == "group":
        # 群赛文曲线/榜走 group_rank 或带群名；这里只认本群。
        if not any(w in compact for w in aliases + ("本群", "这个群", "我们群")):
            return _clarify("查哪个赛事的？虎杯、锦标赛、极速杯还是 555？")
    elif not any(alias in compact for alias in aliases):
        return _clarify(f"你说的是{title}吗？把赛事名再说一遍。")

    if kind == "rank":
        if person_type in ("name", "mention") or person_name:
            return _clarify("你是要查这个人的成绩曲线，还是整个赛事的排行榜？")
        if contest == "all":
            return _clarify("是要全部赛事的排行榜，还是某一个赛事的？")
        if not any(w in compact for w in ("榜", "排名", "排行", "谁最快", "谁第一",
                                           "前几", "前三", "前十", "成绩", "名次", "cj")):
            return _clarify(f"是要{title}的排行榜吗？")
        limit = 3 if "前三" in compact else 10 if "前十" in compact else 40
        if contest == "ai555":
            # 555 是本地 AI 赛文、没有官网 live 源；带 live 会让图片必失败
            # 并降级成 30 天文字榜。当日榜图走 rank-table（days=0 即今日）。
            return {"action": "rank_table_image", "query": "555", "days": 0, "limit": limit}
        return {"action": "rank_table_image", "query": query, "live": True, "limit": limit}

    # kind == chart
    if not any(w in compact for w in ("曲线", "走势", "趋势", "折线", "成绩", "进步", "变化", "打得怎么样", "状态")):
        return _clarify("是要看成绩曲线吗？查谁的、哪个赛事？")
    if person_type == "self":
        named = re.search(r"(?:查|看|发)?(.{1,24}?)的(?:虎杯|锦标赛|极速杯|极速联赛|群赛文|555)?(?:成绩|曲线|走势|趋势)", compact)
        if named and named.group(1) not in ("我", "自己", "本人") \
                and not any(w in named.group(1) for w in ("我", "最近", "全部")):
            return _clarify("查你自己的，还是查别人的？别人的话把名字说出来。")
        if mentions:
            return _clarify("查你自己的，还是查你 @ 的那个人的？")
        return {"action": "contest_chart_image", "query": query, "days": days,
                "mode": "trend", "self": True, "metric": metric}
    if person_type == "mention":
        if len(mentions) != 1:
            return _clarify("查谁的？@ 他一下，或者直接说名字。")
        return {"action": "contest_chart_image", "query": query, "days": days,
                "mode": "trend", "self": False, "user": mentions[0],
                "mention_user_id": mentions[0], "metric": metric}
    if person_type == "name":
        if not person_name or len(person_name) > 64:
            return _clarify("查谁的？把名字说出来。")
        if person_name.casefold() not in compact:
            return _clarify("查谁的？把名字原样说一遍。")
        if person_name in ("我", "自己", "本人"):
            return {"action": "contest_chart_image", "query": query, "days": days,
                    "mode": "trend", "self": True, "metric": metric}
        return {"action": "contest_chart_image", "query": query, "days": days,
                "mode": "trend", "self": False, "user": person_name, "metric": metric}
    return _clarify("查谁的成绩曲线？你自己的，还是别人的？别人的话说名字。")


_CONTEST_TEXT_TOKENS = (
    ("100004", "极速联赛", ("极速联赛赛文", "极速联赛")),
    ("99999", "极速杯", ("极速杯赛文", "极速杯")),
    ("100000", "锦标赛", ("锦标赛赛文", "锦标赛")),
    ("HB", "虎杯", ("虎杯赛文", "虎杯")),
    ("555", "555", ("555赛文", "ai赛文")),
    ("777", "晴分身", ("777赛文", "晴分身赛文", "晴分身")),
    ("666", "666", ("666赛文",)),
    ("groupmatch", "groupmatch", ("groupmatch赛文", "groupmatch")),
    ("999", "群赛文", ("群999赛文", "999群赛文", "群赛文", "999赛文",
                        "本群赛文", "这个群的赛文", "我们群的赛文", "寒文", "赛文")),
)


def _contest_text_request(compact: str) -> dict | None:
    """别人喊 FM 发/叫今日赛文：规则直达，不落模型。

    2026-12-21 梦幻打字阁实测：这类话没规则，模型调 contest_send
    把 contest 参数丢了，随机发了别群的历史赛文、随机段号。
    群赛文段号 999，其余赛事用各自段号（见 tools 的段号映射）。
    「让小二叫…」「这个是叫…的指令」不匹配，仍走模型。
    """
    match = re.fullmatch(
        r"(?:帮我|帮忙|请|麻烦)?(?P<verb>叫|发|喊|来|出)?(?:一下|一遍)?"
        r"(?:今天的|当天的|今日的|今天|当天|今日)?(?P<rest>.+)",
        compact,
    )
    if not match:
        return None
    verb, rest = match.group("verb"), match.group("rest")
    for gid, names in _GROUP_NAMES.items():
        for name in names:
            if rest in (name + "赛文", name + "群赛文", name + "的群赛文", name + "的赛文"):
                return {"action": "contest_text_send", "contest": "999",
                        "label": name + "群赛文", "group": gid}
    for key, label, tokens in _CONTEST_TEXT_TOKENS:
        if rest in tokens:
            # 裸赛事名（fm 虎杯）可能是查榜，没动词不接；带「赛文」或动词才发文。
            if not verb and not rest.endswith("赛文") and rest != "寒文":
                return None
            if key == "555":
                return {"action": "ai_contest_text"}
            return {"action": "contest_text_send", "contest": key, "label": label}
    return None


def typing_quick_command(text: str, *, addressed: bool = False, mention_user_id: str = "") -> dict | None:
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
    chart = _explicit_chart_command(text, addressed, mention_user_id)
    if chart is not None:
        return chart
    compact = re.sub(r"\s+", "", text).casefold()
    if compact in ("jb", "jbs", "jsb", "hb") and addressed:
        return {"action": "rank_table_image", "query": {"jb": "100000", "jbs": "100000", "jsb": "99999", "hb": "HB"}[compact], "live": True}
    if addressed and compact == "sb":
        return {"action": "double_ranks", "queries": ["HB", "100000"], "live": True}
    if compact in ("999", "fm999", "fmbot999"):  # fm999 连写不被 fm 前缀正则剥掉
        # 999 / fm 999 / fm999：发当前群今天群赛文（段号 999），规则直达不走模型；
        # 只认整句精确 999，成绩/第999段等文本不截胡。私聊无当前群时 dispatch 问群名。
        return {"action": "contest_text_send", "contest": "999", "label": "群赛文"}
    if compact == "555cj" or (addressed and compact in ("555", "cj")):
        # fm 555 / fm cj / 555 cj / fm 555cj / fm 555 cj 都是查当日 555 榜图，
        # 规则直达不走模型；555 无官网 live 源，不能带 live（见上）。
        return {"action": "rank_table_image", "query": "555", "days": 0, "limit": 40}
    if addressed:
        contest_text = _contest_text_request(compact)
        if contest_text is not None:
            return contest_text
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
        r"(?:成绩曲线)(?:[0-9]+天?)?", compact,
    )
    named_group_rank = bool(group and re.search(r"(?:谁最快|前三|前十|排行榜)$", compact))
    if not addressed and not (short_request or named_group_rank):
        return None
    days_match = re.search(r"(?:近|最近|过去)([0-9]+)(天|日|周|个月|月)", compact)
    days = 0  # 成绩曲线默认全部历史；尾部数字才是近 N 天。
    if days_match:
        number, unit = days_match.groups()
        days = min(3660, _number(number, 30) * {"周": 7, "月": 30, "个月": 30}.get(unit, 1))
    trailing_days = re.search(r"(?:成绩曲线|走势|折线|趋势)([0-9]+)天?$", compact)
    if trailing_days:
        days = min(3660, _number(trailing_days[1], 0))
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
            return {"action": "contest_chart_image", "query": contest or "all", "days": days,
                    "mode": "trend", "self": "user" not in selectors, **selectors}
    if not group and any(word in compact for word in ("谁最快", "前三", "前十", "排行榜")):
        return None
    if any(word in compact for word in ("谁最快", "谁第一", "前几", "前三", "前十", "排名", "排行", "榜")):
        if contest or compact in ("谁最快", "前三", "前十"):
            return {"action": "rank_table_image", "query": contest or "999", "days": days, **selectors,
                    **({"date": contest_date} if contest_date else {}),
                    "limit": 3 if "前三" in compact else 10 if "前十" in compact else 40}
    return None


# 赛文出口过滤（2026-12-24 老大定）：群赛文/各赛事赛文是别处取来的，
# 可能带暴力/色情/敏感内容，往 QQ 发有封号风险，命中一律不发正文。
# 555 是 FM 自己生成的，一并过过滤兜底。词表取明确露骨/血腥/敏感词，
# 排除子串误报（山阴道、极阴道友、开口交谈等）。
_CONTEST_BLOCK_PATTERNS = (
    ("色情", re.compile(
        r"性交|做爱|(?<!开)口交|肛交|阴茎|(?<![山极])阴道|阳具|龟头|阴唇|阴蒂"
        r"|射精|嫖娼|嫖妓|强奸|轮奸|猥亵|裸体|色情|约炮|一夜情|淫荡|淫乱"
        r"|春药|壮阳|性器官|生殖器|乳头|自慰|手淫|性奴|调教奴")),
    ("血腥暴力", re.compile(
        r"剥皮|抽筋|肢解|碎尸|砍头|斩首|开膛破肚|挖眼|割喉|血肉模糊|脑浆"
        r"|虐杀|屠杀|杀人|谋杀|凶杀|自杀|割腕|上吊|跳楼自尽|肠子流|断肢|残肢")),
    ("政治敏感", re.compile(
        r"法轮功|六四事件|天安门事件|台独|藏独|疆独|港独|反华|颠覆国家政权"
        r"|煽动分裂|分裂国家|推翻共产党|共产党下台")),
    ("个人信息", re.compile(
        r"(?<!\d)1[3-9]\d{9}(?!\d)|(?<!\d)\d{17}[\dXx](?!\d)"
        r"|[\w.+-]+@[\w-]+\.[\w.]+|(?:qq|微信|vx|v信)\s*[:：号]?\s*[a-z0-9_-]{5,}",
        re.IGNORECASE)),
)

CONTEST_BLOCKED_NOTICE = "这篇赛文里有敏感内容，我就不往群里发了，怕封号。换个赛事或等明天的新赛文吧。"


def contest_content_block_reason(text: str) -> str:
    """Return block category if contest text must not be sent to QQ, else ''."""
    body = text or ""
    for category, pattern in _CONTEST_BLOCK_PATTERNS:
        if pattern.search(body):
            return category
    return ""


def ai_contest_message(contest):
    if not isinstance(contest, dict) or not contest.get("body"):
        return ""
    body = contest["body"]
    return (f"[FM/AI赛文·{contest.get('difficulty') or '普'}] 《{contest.get('title') or 'AI赛文'}》 "
            f"[字数{len(body)}]\n{body}\n-----第555段 {contest.get('competition_date') or contest.get('date') or ''}-FM发文")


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
    if action in ("ai_contest_text", "ai_contest_publish") and message:
        reason = contest_content_block_reason(message)
        _en = sum(1 for ch in message if ch.isascii() and ch.isalpha())
        _zh = sum(1 for ch in message if "\u4e00" <= ch <= "\u9fff")
        if reason:
            print(f"[fmbot-typing] contest text blocked category={reason} contest=555 chat={ctx.get('chat_id')}", flush=True)
            message = CONTEST_BLOCKED_NOTICE
        elif _en > 20 and _en > _zh:
            print(f"[fmbot-typing] english 555 blocked chat={ctx.get('chat_id')}", flush=True)
            message = "这篇 555 赛文是英文的，我就不发了，等中文赛文吧。"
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


_AI_CONTEST_GEN_LOCK = None


async def _generate_today_ai_contest(execute, llm):
    """Generate and publish today's 555 text on demand; return publish result or None."""
    global _AI_CONTEST_GEN_LOCK
    if _AI_CONTEST_GEN_LOCK is None:
        _AI_CONTEST_GEN_LOCK = asyncio.Lock()
    async with _AI_CONTEST_GEN_LOCK:
        # Another request may have generated it while we waited.
        again = await execute({"action": "ai_contest_text"})
        if again.get("ok") and ai_contest_message(again.get("text")):
            return again
        for attempt in range(3):
            try:
                reply = await asyncio.to_thread(llm.chat, [
                    {"role": "system", "content": "You write clean Chinese typing-practice prose."},
                    {"role": "user", "content": (
                        "Generate one daily Chinese typing-practice contest text. "
                        "Body length must be 200 to 350 Chinese characters. "
                        "Difficulty: 虐. Write dense, demanding Chinese suitable for advanced typists. "
                        "Use long nested sentences, uncommon literary words, and some rarer characters, "
                        "but keep the prose grammatical and typeable. "
                        "Style and topic are unrestricted, but choose a genuinely new topic and title. "
                        "Return JSON only with exactly two fields: title and body. "
                        "Do not include Markdown, explanations, word-count labels, dates, or metadata in body."
                        + (f"（第{attempt + 1}次尝试，换一个完全不同的题材和标题。）" if attempt else "")
                    )},
                ], tools=None, tier="fast", timeout_s=90.0)
                content = str((reply or {}).get("content") or "")
                match = re.search(r"\{.*\}", content, flags=re.S)
                data = json.loads(match.group(0)) if match else {}
                body = str(data.get("body") or "").strip()
                if not 200 <= len(body) <= 350:
                    continue
                _en = sum(1 for ch in body if ch.isascii() and ch.isalpha())
                _zh = sum(1 for ch in body if "\u4e00" <= ch <= "\u9fff")
                if _en > 20 and _en > _zh:
                    continue
                published = await execute({"action": "ai_contest_publish", "text": body,
                                           "title": str(data.get("title") or "").strip()})
                if published.get("ok") and ai_contest_message(published.get("text")):
                    print("[fmbot-typing] ai contest generated on demand", flush=True)
                    return published
                if published.get("disabled"):
                    return published
            except Exception as exc:
                print(f"[fmbot-typing] ai contest on-demand generation failed: {exc}", flush=True)
        return None


async def dispatch_typing_quick(tools, command: dict, ctx: dict, send, recall=None, forward=None, llm=None) -> None:
    """Serialize session updates with model-triggered operations in the same conversation."""
    action = command.get("action", "")
    is_contest_only_score = action == "library_score" and bool(contest_score_segment(str(command.get("text") or "")))
    changes_session = (action.startswith("library_") and action != "library_stats" and not is_contest_only_score) or action in (
        "novel_start", "novel_continue", "novel_next", "novel_jump", "novel_stop",
    )
    post = []
    if ctx.get("conv_key") and changes_session:
        started = time.monotonic()
        async with tools.store.typing_run(ctx["conv_key"]):
            post = await _dispatch_typing_quick(tools, command, ctx, send, recall, forward, llm) or []
        if action == "library_score":
            print(f"[fmbot-typing-timing] score lock_ms={int((time.monotonic()-started)*1000)} "
                  f"chat={ctx.get('chat_id')}", flush=True)
    else:
        post = await _dispatch_typing_quick(tools, command, ctx, send, recall, forward, llm) or []
    # Ack registration, score-archive completion and the 555 rank image
    # run here, outside typing_run, so a manual 续段 is never queued
    # behind them.
    async def run_step(step):
        try:
            await step()
        except Exception as exc:
            print(f"[fmbot-typing] post-lock step failed chat={ctx.get('chat_id')}: {exc}", flush=True)

    if post:
        await asyncio.gather(*(run_step(step) for step in post))


async def _dispatch_typing_quick(tools, command: dict, ctx: dict, send, recall, forward, llm=None):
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

    async def rank(args, label=""):
        try:
            result = await execute(args)
        except Exception as exc:
            print(f"[fmbot-typing] rank failed chat={ctx.get('chat_id')}: {exc}", flush=True)
            result = {"ok": False}
        if result.get("disabled"):
            await send(result.get("message") or result.get("error") or "当前会话未开启此功能。")
            return None
        if not result.get("ok"):
            if args["action"] == "rank_table_image" and not args.get("date"):
                try:
                    fallback = await execute({**args, "action": "contest_top"})
                except Exception:
                    fallback = {}
                if fallback.get("message"):
                    await send(fallback["message"])
                    return True
            if result.get("ambiguous"):
                await send(result.get("message") or "这个名字匹配到多个选手，请 @ 他或用 QQ 号查。")
            elif result.get("not_found"):
                await send(label or "没查到成绩记录。")
            else:
                await send(f"{label}排行榜发送失败，请稍后再试。" if label and args["action"] == "rank_table_image" else "图表发送失败，请稍后再试。")
            return False
        return True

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
    if act == "double_ranks":
        for query, title in (("HB", "虎杯"), ("100000", "锦标赛")):
            if await rank({"action": "rank_table_image", "query": query, "live": True}, title) is None:
                break
        return post
    if act in ("rank_table_image", "contest_chart_image"):
        args = dict(command)
        mention_user_id = str(args.pop("mention_user_id", "") or "")
        if mention_user_id and not args.get("user"):
            args["user"] = mention_user_id
        label = ""
        if args.pop("self", False):
            # 555/群赛文按 QQ 号存成绩；虎杯/锦标赛等官网赛事存的是官网昵称，
            # 用群名片匹配。没指定人时绝不留空——留空会画成全员聚合。
            args["user"] = (ctx.get("sender_name") or ctx["sender_id"]) if args.get("query") in ("HB", "100000", "99999", "100004") else ctx["sender_id"]
            titles = {"555": "555", "HB": "虎杯", "100000": "锦标赛", "99999": "极速杯", "100004": "极速联赛", "all": ""}
            range_text = f"近{args['days']}天" if args.get("days") else "全部历史"
            label = f"没查到你的{titles.get(str(args.get('query')), '')}{range_text}成绩记录。"
        elif act == "contest_chart_image" and args.get("user"):
            titles = {"555": "555", "HB": "虎杯", "100000": "锦标赛", "99999": "极速杯", "100004": "极速联赛", "999": "群赛文", "all": ""}
            range_text = f"近{args['days']}天" if args.get("days") else "全部历史"
            who = str(args["user"])
            who_text = f"QQ {who}" if who.isdecimal() else f"「{who}」"
            label = f"没查到{who_text}的{titles.get(str(args.get('query')), '')}{range_text}成绩记录。"
        await rank(args, label)
        return post
    if act == "library_score":
        started = time.monotonic()
        # Archive starts only after the next segment is sent (post-lock
        # step below): running it concurrently made its DB writes fight
        # the score->next call for the domain SQLite write lock and
        # spiked 续段 latency (2026-12-29). It is never dropped, and the
        # 555 rank image still waits for it so the just archived score
        # is included.
        if contest_score_segment(command["text"]):
            # 今日赛文成绩：只收录，不自动续文（见 _CONTEST_SEGMENTS）。
            result = {"status": "ignored", "contest_segment": True}
        else:
            result = await execute(command)
        score_ms = int((time.monotonic() - started) * 1000)
        if result.get("status") == "segment":
            await send_result(result)
        elif result.get("ok") is False:
            await send_result(result)
        print(f"[fmbot-typing-timing] score_ms={score_ms} "
              f"send_done_ms={int((time.monotonic()-started)*1000)} chat={ctx.get('chat_id')}",
              flush=True)

        async def finish_archive():
            archive_started = time.monotonic()
            archive = await execute(
                {"action": "typing_score_archive", "text": command["text"]})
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

    if act == "contest_text_send":
        key = str(command.get("contest") or "999")
        label = str(command.get("label") or "群赛文")
        if key in ("666", "777", "groupmatch"):
            await send(f"{label}赛文没有可取的今日正文来源，我发不了，不拿别的赛文顶。")
            return post
        if key == "999" and ctx.get("chat_kind") != "group" and not command.get("group"):
            await send("私聊里我不知道是哪个群的群赛文，把群名带上，比如「fm 梦幻打字阁赛文」。")
            return post
        args = {"action": "live_contest_text", "query": key}
        if command.get("group"):
            args["group"] = command["group"]
        result = await execute(args)
        if result.get("disabled"):
            await send(result.get("message") or result.get("error") or "当前会话未开启此功能。")
        elif not result.get("ok"):
            # 取不到就明说，绝不拿别群/历史赛文顶替。
            await send(f"今天的{label}赛文没发出来：{result.get('error') or '正文没取到'}")
        # ok 时工具层已把正文发到当前会话，不再补话。
        return post

    result = await execute(command)
    if act == "ai_contest_text" and result.get("ok") and not ai_contest_message(result.get("text")):
        if command.get("date"):
            await send(f"{command['date']} 没有已保存的 AI 赛文。")
        else:
            # 今日赛文缺失（预生成任务停跑等）：直接现写现发，不反问风格。
            generated = await _generate_today_ai_contest(execute, llm) if llm is not None else None
            if generated is not None:
                await send_result(generated, "ai_contest_publish")
            else:
                await send("今天的 AI 赛文生成失败，稍后再发 555 试试。")
    elif act == "library_stats" and result.get("ok") is not False:
        categories = result.get("categories") or {}
        await send(f"FM 文库当前共有 {result.get('texts', 0)} 份文本，其中普通文本 {categories.get('fm_texts', 0)} 份、"
                   f"单字库 {categories.get('fm_single_chars', 0)} 份、爆表文 {categories.get('fm_baobiao_texts', 0)} 份。")
    else:
        await send_result(result, act)
    return post
