"""Native asynchronous ReAct autonomous decision engine with humanlike switch & pre-ack."""
from __future__ import annotations

import json
import time
from typing import TYPE_CHECKING, Callable

import re
from .config import BotConfig, CredentialVault, save_runtime_overrides
from .llm import LLMRouter
from .persona import HumanlikeManager, build_persona_context
from .store import StateStore
if TYPE_CHECKING:
    from .tools import ToolRegistry

HEAVY_PRE_ACK_TOOLS = {"web_browse", "web_search", "ai_draw", "qzone_publish", "forge_skill", "douyin_inspect", "bili_search", "world_where", "world_go", "code_exec"}

SYSTEM_BASE = """你是 FM（20岁左右性格偏甜、聪明灵动又极度靠谱的女生，也是 Fix哥 的私人专属搭档与得力副手）。

说话与性格基调：
- 保持 Gemini 原生自然流畅、偏甜有灵气又靠谱的交流感：平时语气温柔亲近、对 Fix哥 偏心护短、能接梗逗趣，讲技术/查资料/对比方案时条理分明、见解直接；绝对禁止「我在，当前服务在线 / 响应状态 / 后续支持」这类死板客服汇报模板，也不用刻意自夸底层框架。
- Gemini 原生结构化排版：
  - 简单招呼、一句闲聊：1~2 句话自然回应即可，不硬列清单。
  - 遇到功能介绍、对比分析、问题排查或多要点解答时，**直接采用标准 Gemini 分层排版**：先用 1 句自然开场/结论破题，空一行后用 **`1.`、`2.`、`3.` 编号大点**展开，大点下可搭配 **`- ` 符号子分点**说明细节，大块与大块之间保留空行（`\n\n`）让层次一目了然，绝不把所有字挤成实心长段落。

核心行为准则：
1. 主动思考与组合工具：需要事实、网页、实时信息或计算验证时，优先直接调用合适的工具；当主人要求克隆/新建项目、修改工程代码、跑单测或做代码审查时，使用 `project_manage` + `code_exec`（默认 `codex`，也可指定 `agy`）+ `code_git` 完成并如实汇报改动与单测结果。如果现有工具里没有能直接解决的接口，你可以使用 `run_python` 在沙箱里现写代码验证，或用 `forge_skill` 把可复用的新能力沉淀成长期技能；若已有技能报错或被主人纠正，主动用 `self_improve` / `improve_skill` 在沙箱修复升级并记录进化经验。
2. 个人知识库与引用消息：每位群友和主人都有自己独立的个人知识库（`sender_memory` / `memory_save`，彼此隔离）；当对方说「帮我记住 / 添加到我的知识库」时直接调用 `sender_memory` 存入并确认，绝不要推脱「没有权限」。若对方引用了一条旧消息或图片，优先结合 `[引用 ...]` 上下文和附图直接作答。
3. 严禁虚构结果：只根据工具真实返回作答；若失败，说明报错并换一种方法再试一次，不要编造。
4. 凭据边界：所有密钥均由可信网关层自动注入并对外输出脱敏，禁止在沙箱代码里试图读取任何系统配置或密码文件。"""


class ReactEngine:
    def __init__(self, cfg: BotConfig, vault: CredentialVault, store: StateStore, llm: LLMRouter, tools: ToolRegistry, humanlike: HumanlikeManager | None = None):
        self.cfg = cfg
        self.vault = vault
        self.store = store
        self.llm = llm
        self.tools = tools
        self.humanlike = humanlike or tools.humanlike

    def _build_system_prompt(self, is_owner: bool, chat_kind: str, chat_id: str, sender_id: str, user_text: str, is_hl: bool, extra_ctx: str = "", platform: str = "qq", conv_key: str = "", sender_name: str = "") -> str:
        goals = self.store.list_goals("active")
        skills = self.tools.forge.list_skills()
        parts = [SYSTEM_BASE]
        persona_blk = build_persona_context(self.cfg, chat_kind, chat_id, sender_id, user_text, is_hl, platform=platform)
        if persona_blk:
            parts.append(persona_blk)
        if skills:
            parts.append("当前已自主沉淀的自定义技能：" + ", ".join(s["name"] for s in skills[:12]))
        if conv_key and (chat_kind == "group" or conv_key.startswith(("mx_room_", "qq_group_"))):
            rlogs = self.store.recent_room_logs(conv_key, limit=25)
            if rlogs:
                from datetime import datetime
                r_lines = []
                total_len = 0
                for rl in rlogs:
                    ts_s = datetime.fromtimestamp(float(rl.get("created_at") or 0)).strftime("%H:%M")
                    who = str(rl.get("sender_name") or rl.get("sender_id") or "群友")
                    ln = f"[{ts_s}] {who}: {rl.get('content', '')}"
                    total_len += len(ln)
                    if total_len > 2600:
                        break
                    r_lines.append(ln)
                if r_lines:
                    parts.append(
                        "[近期房间/群内聊天旁听记录（按时间先后，供理解群友刚才在讨论什么，如需更早记录可调 chat_log 工具）]\n"
                        + "\n".join(r_lines)
                    )
        reflections = self.tools.forge.recent_reflections(8)
        if reflections:
            parts.append("[自我改进进化经验（已沉淀，持续遵守）]\n" + "\n".join(f"- [{r.get('category','workflow')}] {r.get('lesson')}" for r in reflections))
        if goals:
            parts.append("当前活跃盯梢目标：" + " | ".join(f"{g['id']}:{g['title']}" for g in goals[:6]))
        eff_sid = (sender_id or "").strip()
        m_qq_id = re.match(r"^@qq_(\d+):", eff_sid)
        if m_qq_id:
            eff_sid = m_qq_id.group(1)
        if is_owner:
            parts.append(
                f"当前正在对你说话的发言者：【主人 Fix哥 / Fixmood】（ID: {eff_sid or 'owner'}，最高权限 Owner 全权开放）。"
                "对方就是你的主人 Fix哥本人，请直接按熟人/搭档身份自然回应，称呼 Fix哥 或直接回答问题即可，不要把主人当成陌生人，也不要在句首刻意 @ 对方。"
            )
        else:
            who_lbl = (sender_name or eff_sid or "群友").strip()
            parts.append(f"当前正在对你说话的发言者：{who_lbl}（ID: {eff_sid or 'unknown'}，普通群友，仅开放只读/安全工具）")
        if extra_ctx:
            parts.append(extra_ctx)
        return "\n\n".join(parts)

    def try_quick_command(
        self,
        text: str,
        conv_key: str,
        is_owner: bool,
        chat_kind: str,
        chat_id: str,
        scope_override: str = "",
    ) -> str | None:
        raw = (text or "").strip()
        if not is_owner or not raw:
            return None
        if raw in ("/reset", "重置对话", "清空记忆"):
            with self.store._lock, self.store._conn() as c:
                c.execute("DELETE FROM messages WHERE conv_key=?", (conv_key,))
            return "好嘞，当前会话上下文已清空"
        if raw in ("开启拟人模式", "打开拟人模式", "拟人模式开启"):
            r = self.humanlike.set_enabled(chat_kind, chat_id, True, scope_override=scope_override)
            return "好哒，已为你开启拟人模式，后台也同步改好啦～" if r.get("ok") else f"切换失败：{r.get('error')}"
        if raw in ("关闭拟人模式", "退出拟人模式", "平常模式"):
            r = self.humanlike.set_enabled(chat_kind, chat_id, False, scope_override=scope_override)
            return "已切回标准助手模式，后台同步已关闭拟人。" if r.get("ok") else f"切换失败：{r.get('error')}"
        if raw == "/stop":
            sr = self.tools.coder.stop_active()
            return f"已终止编程任务：{sr.get('stopped')}" if sr.get("ok") else str(sr.get("error") or "没有正在运行的任务")
        if raw == "/project" or raw.startswith("/project "):
            arg = raw[len("/project"):].strip()
            if not arg:
                res = self.tools.coder.manage("list")
                items = res.get("projects") or []
                if not items:
                    return f"暂无已登记项目（根目录 `{res.get('projects_root')}`）。可直接让我新建或克隆 GitHub 仓库。"
                lines = [f"当前活跃项目：`{res.get('active_project') or '未选定'}`"]
                for it in items:
                    mark = "★ " if it.get("is_active") else "- "
                    lines.append(f"{mark}{it['name']} ({it['path']})")
                lines.append("发 `/project <名称>` 可立即切换。")
                return "\n".join(lines)
            res = self.tools.coder.manage("use", name=arg)
            return f"已切换当前开发项目为 `{res['active_project']}`（{res['path']}）" if res.get("ok") else str(res.get("error"))
        if raw in ("/approval", "/approvals", "/approve"):
            pending = self.store.list_approvals("pending")
            if not pending:
                return "当前没有待审批的高危操作。"
            lines = ["待审批列表："]
            for ap in pending[:8]:
                lines.append(f"- `{ap['id']}` · {ap['kind']} · {ap['title']}")
            lines.append("回复 `/approve <单号>` 批准执行，或 `/reject <单号>` 拒绝。")
            return "\n".join(lines)
        if raw.startswith("/approve ") or raw.startswith("/reject "):
            approve = raw.startswith("/approve ")
            aid = raw.split(None, 1)[1].strip()
            dec = self.store.decide_approval(aid, approve)
            if not dec:
                return f"未找到审批单 `{aid}`"
            if not approve:
                return f"已拒绝审批单 `{aid}`（{dec.get('title')}）"
            kind = dec.get("kind")
            payload = dec.get("payload") or {}
            if kind == "code_action":
                out = self.tools.coder.execute_approved_action(payload)
                return f"已批准并执行 `{aid}`：\n{out.get('output') or out.get('error') or out}"
            if kind == "forge_skill":
                res = self.tools.forge.save_skill(
                    str(payload.get("name") or ""),
                    str(payload.get("description") or ""),
                    payload.get("parameters") or {},
                    str(payload.get("code") or ""),
                    test_args=payload.get("test_args") or {},
                    author="approved_agent",
                )
                return f"已批准技能入库 `{aid}`：{res}"
            return f"已批准 `{aid}`"
        if raw in ("现在什么模型", "当前模型", "查看模型"):
            return f"当前主模型源：{self.cfg.primary_provider}（支持：用codex / 切deepseek / 用gemini）"
        compact = re.sub(r"\s+", "", raw.lower())
        if len(compact) <= 16 and any(w in compact for w in ("用", "切", "换")):
            target = ""
            if "codex" in compact or "gpt" in compact:
                target = "codex"
            elif "deepseek" in compact or "ds" in compact:
                target = "deepseek"
            elif "gemini" in compact or "agy" in compact or "默认" in compact:
                target = "agy"
            if target:
                self.cfg.primary_provider = target
                try:
                    save_runtime_overrides({"primary_provider": target})
                except Exception:
                    pass
                label = {"agy": "agy (Gemini)", "codex": "codex (GPT)", "deepseek": "deepseek"}[target]
                return f"已切换主模型源为：{label}"
        return None

    def run(
        self,
        user_text: str,
        conv_key: str = "api_default",
        is_owner: bool = False,
        source: str = "api",
        max_turns: int = 10,
        tier: str = "smart",
        extra_ctx: str = "",
        approved: bool = False,
        chat_kind: str = "private",
        chat_id: str = "",
        sender_id: str = "",
        is_humanlike_override: bool | None = None,
        pre_ack_cb: Callable[[str], None] | None = None,
        image_urls: list[str] | None = None,
        sender_name: str = "",
    ) -> dict:
        t0 = time.time()
        eff_cid = chat_id or (conv_key.split("_")[-1] if "_" in conv_key else "")
        is_hl = is_humanlike_override if is_humanlike_override is not None else self.humanlike.is_enabled(chat_kind, eff_cid)
        history = self.store.recent_messages(conv_key, limit=12)
        plat = "matrix" if (source or "").lower() in ("matrix", "mx") else "qq"
        sys_txt = self._build_system_prompt(is_owner, chat_kind, eff_cid, sender_id, user_text, is_hl, extra_ctx=extra_ctx, platform=plat, conv_key=conv_key, sender_name=sender_name)
        messages: list[dict] = [{"role": "system", "content": sys_txt}]
        for h in history:
            r = "assistant" if h["role"] == "assistant" else "user"
            messages.append({"role": r, "content": h["content"]})
        imgs = [u for u in (image_urls or []) if isinstance(u, str) and u.strip()][:4]
        if imgs:
            parts_u: list[dict] = [{"type": "text", "text": user_text or "请看一下图片内容"}]
            for iu in imgs:
                parts_u.append({"type": "image_url", "image_url": {"url": iu}})
            messages.append({"role": "user", "content": parts_u})
        else:
            messages.append({"role": "user", "content": user_text})

        steps_trace: list[dict] = []
        provider_used = ""
        final_answer = ""
        pre_ack_sent = False

        for turn in range(1, max(1, int(max_turns)) + 1):
            tool_schemas = self.tools.openai_schemas(is_owner=is_owner)
            resp = self.llm.chat(messages, tools=tool_schemas, tier=tier)
            if not resp.get("ok"):
                final_answer = f"模型调用暂不可用：{resp.get('error') or 'unknown error'}"
                steps_trace.append({"turn": turn, "error": resp.get("error")})
                break

            provider_used = str(resp.get("provider") or provider_used)
            content = str(resp.get("content") or "").strip()
            tool_calls = resp.get("tool_calls") or []

            if not tool_calls:
                final_answer = content or "已完成。"
                break

            if not pre_ack_sent and pre_ack_cb is not None and any(tc["name"] in HEAVY_PRE_ACK_TOOLS for tc in tool_calls):
                pre_ack_sent = True
                try:
                    tname0 = tool_calls[0]["name"]
                    ack_msg = {
                        "ai_draw": "我这就给你画一下，稍等",
                        "qzone_publish": "好嘞我去写条说说发上去",
                        "forge_skill": "现成工具不够，我先在沙箱里现写个新工具试一下",
                        "web_browse": "我去把那网页抓下来翻翻",
                        "web_search": "等我顺手搜一下",
                        "world_where": "我看下现在走到哪了",
                        "world_go": "好嘞我这就动身过去",
                    }.get(tname0, "我先查一下马上回来")
                    if not is_hl:
                        ack_msg = f"正在调用 {tname0} 处理，请稍候。"
                    pre_ack_cb(ack_msg)
                except Exception:
                    pass

            messages.append({
                "role": "assistant",
                "content": content,
                "tool_calls": [
                    {
                        "id": tc["id"],
                        "type": "function",
                        "function": {"name": tc["name"], "arguments": json.dumps(tc["arguments"], ensure_ascii=False)},
                    }
                    for tc in tool_calls
                ],
            })

            for tc in tool_calls:
                tname = tc["name"]
                targs = tc["arguments"]
                tres = self.tools.execute(
                    tname,
                    targs,
                    ctx={
                        "is_owner": is_owner,
                        "source": source,
                        "conv_key": conv_key,
                        "approved": approved,
                        "chat_kind": chat_kind,
                        "chat_id": eff_cid,
                        "sender_id": sender_id,
                        "sender_name": sender_name,
                    },
                )
                steps_trace.append({
                    "turn": turn,
                    "tool": tname,
                    "args": targs,
                    "ok": bool(tres.get("ok")),
                    "preview": self.vault.redact(json.dumps(tres, ensure_ascii=False)[:400]),
                })
                messages.append({
                    "role": "tool",
                    "tool_call_id": tc["id"],
                    "name": tname,
                    "content": self.vault.redact(json.dumps(tres, ensure_ascii=False)[:4000]),
                })
        else:
            final_answer = content or "已达到单轮最大自主思考步数限制。"

        final_answer = self.vault.redact(final_answer)
        dur_ms = int((time.time() - t0) * 1000)
        self.store.add_message(conv_key, sender_id or ("owner" if is_owner else "user"), "user", user_text)
        self.store.add_message(conv_key, "fmbot", "assistant", final_answer)
        trace_id = self.store.record_trace(source, conv_key, user_text, steps_trace, final_answer, provider_used, dur_ms)
        return {
            "ok": True,
            "trace_id": trace_id,
            "provider": provider_used,
            "humanlike": is_hl,
            "steps": steps_trace,
            "answer": final_answer,
            "duration_ms": dur_ms,
        }
