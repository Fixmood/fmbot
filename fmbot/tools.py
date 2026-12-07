"""Unified ToolRegistry: built-in tools, external microservice bridges, & hot-loaded SkillForge skills."""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Callable
from urllib.request import Request, urlopen

from .config import BotConfig, CredentialVault, WORKSPACE_DIR
from .sandbox import browse_url_sandbox, run_python_sandbox, run_shell_sandbox
from .skill_forge import SkillForge
from .store import StateStore


def _http_json(url: str, payload: dict | None = None, timeout_s: float = 15.0, headers: dict | None = None) -> dict:
    hdrs = dict(headers or {})
    data = None
    method = "GET"
    if payload is not None:
        method = "POST"
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
    req = Request(url, data=data, headers=hdrs, method=method)
    with urlopen(req, timeout=timeout_s) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


class ToolRegistry:
    def __init__(self, cfg: BotConfig, vault: CredentialVault, store: StateStore, forge: SkillForge):
        self.cfg = cfg
        self.vault = vault
        self.store = store
        self.forge = forge
        self._specs: dict[str, dict] = {}
        self._handlers: dict[str, Callable[[dict, dict], Any]] = {}
        self._register_builtins()

    def register(
        self,
        name: str,
        description: str,
        parameters: dict,
        handler: Callable[[dict, dict], Any],
        owner_only: bool = False,
    ) -> None:
        self._specs[name] = {
            "type": "function",
            "function": {
                "name": name,
                "description": description,
                "parameters": parameters,
            },
            "_owner_only": owner_only,
        }
        self._handlers[name] = handler

    def openai_schemas(self, is_owner: bool = False) -> list[dict]:
        out: list[dict] = []
        for name, spec in self._specs.items():
            if spec.get("_owner_only") and not is_owner:
                continue
            out.append({"type": "function", "function": spec["function"]})
        # Dynamically expose all SkillForge custom skills as first-class native tools
        for sk in self.forge.list_skills():
            sname = sk.get("name", "")
            if not sname or sname in self._specs:
                continue
            out.append({
                "type": "function",
                "function": {
                    "name": sname,
                    "description": f"[Custom Skill] {sk.get('description', '')}",
                    "parameters": sk.get("parameters") or {"type": "object", "properties": {}},
                },
            })
        return out

    def execute(self, name: str, arguments: dict, ctx: dict | None = None) -> dict:
        ctx = ctx or {}
        is_owner = bool(ctx.get("is_owner", False))
        spec = self._specs.get(name)
        if spec:
            if spec.get("_owner_only") and not is_owner:
                return {"ok": False, "error": f"Permission denied: `{name}` requires owner authorization."}
            try:
                res = self._handlers[name](arguments or {}, ctx)
                return res if isinstance(res, dict) else {"ok": True, "result": res}
            except Exception as exc:
                return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

        # Try SkillForge custom skill
        sk = self.forge.get_skill(name)
        if sk:
            return self.forge.execute_skill(name, arguments or {})
        return {"ok": False, "error": f"Unknown tool: {name}"}

    def _register_builtins(self) -> None:
        # 1. Sandboxed Python / Shell / Browser
        self.register(
            "run_python",
            "在隔离沙箱中运行 Python 脚本并返回标准输出（环境变量与系统密钥完全隔离）。可定义 `def run(args: dict):`。",
            {
                "type": "object",
                "properties": {
                    "code": {"type": "string", "description": "Python code to run"},
                    "args": {"type": "object", "description": "Optional JSON args passed to ARGS / run(ARGS)"},
                },
                "required": ["code"],
            },
            lambda a, _c: run_python_sandbox(str(a.get("code") or ""), WORKSPACE_DIR, args=a.get("args") or {}),
        )
        self.register(
            "run_shell",
            "在隔离工作区内执行受限 Bash 命令（检查目录、处理文本、运行 curl 等）。",
            {
                "type": "object",
                "properties": {"command": {"type": "string"}},
                "required": ["command"],
            },
            lambda a, _c: run_shell_sandbox(str(a.get("command") or ""), WORKSPACE_DIR),
            owner_only=True,
        )
        self.register(
            "web_browse",
            "打开并解析任意 http/https 网页正文（优先使用无头 Chromium 渲染动态页面，无法启动时回落 HTTP 抓取）。",
            {
                "type": "object",
                "properties": {"url": {"type": "string"}},
                "required": ["url"],
            },
            lambda a, _c: browse_url_sandbox(str(a.get("url") or ""), WORKSPACE_DIR),
        )

        # 2. Credential-isolated Tavily Search
        def _tavily_search(a: dict, _c: dict) -> dict:
            q = str(a.get("query") or "").strip()
            if not q:
                return {"ok": False, "error": "query required"}
            if not self.vault.tavily_keys:
                return {"ok": False, "error": "No Tavily API keys configured in vault"}
            last_err = ""
            for k in self.vault.tavily_keys:
                try:
                    res = _http_json(
                        "https://api.tavily.com/search",
                        {"api_key": k, "query": q, "max_results": min(8, int(a.get("max_results") or 5))},
                        timeout_s=15.0,
                    )
                    items = [{"title": r.get("title"), "url": r.get("url"), "content": str(r.get("content") or "")[:360]} for r in (res.get("results") or [])]
                    return {"ok": True, "query": q, "results": items}
                except Exception as exc:
                    last_err = str(exc)
            return {"ok": False, "error": last_err}

        self.register(
            "web_search",
            "使用内置搜索池检索全网最新资讯与事实（密钥自动由网关代注入，模型不可见）。",
            {
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "max_results": {"type": "integer", "default": 5},
                },
                "required": ["query"],
            },
            _tavily_search,
        )

        # 3. Muse SkillForge (autonomous tool creation & hot persistence)
        def _forge_skill(a: dict, ctx: dict) -> dict:
            name = str(a.get("name") or "").strip()
            desc = str(a.get("description") or "").strip()
            schema = a.get("parameters") or {"type": "object", "properties": {}}
            code = str(a.get("code") or "")
            test_args = a.get("test_args") or {}
            chk = self.forge.test_candidate(name, code, test_args=test_args)
            if not chk.get("ok"):
                return chk
            if self.cfg.require_approval_for_forge and not ctx.get("approved"):
                apr = self.store.create_approval(
                    "forge_skill",
                    f"上线自造工具 `{name}`: {desc[:60]}",
                    {"name": name, "description": desc, "parameters": schema, "code": code, "test_args": test_args},
                    conv_key=str(ctx.get("conv_key") or ""),
                )
                return {"ok": True, "pending_approval": True, "approval": apr, "smoke_stdout": chk.get("stdout", "")}
            return self.forge.save_skill(name, desc, schema, code, test_args=test_args, author=str(ctx.get("source") or "agent"))

        self.register(
            "forge_skill",
            "【Muse 自主造工具】当缺少某功能时，自己编写一个带 `def run(args: dict):` 的 Python 脚本并在沙箱验证通过后，注册为可反复直接调用的新技能。",
            {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "Snake-case tool name, e.g. check_btc_price"},
                    "description": {"type": "string", "description": "What this tool does and when to use it"},
                    "parameters": {"type": "object", "description": "JSON schema properties object"},
                    "code": {"type": "string", "description": "Python module defining `def run(args: dict): ...`"},
                    "test_args": {"type": "object", "description": "Arguments used to smoke-test `run()` in sandbox"},
                },
                "required": ["name", "description", "code"],
            },
            _forge_skill,
            owner_only=True,
        )
        self.register(
            "list_custom_skills",
            "查看 Agent 已自主打造并沉淀下来的自定义技能列表。",
            {"type": "object", "properties": {}},
            lambda _a, _c: {"ok": True, "skills": self.forge.list_skills()},
        )

        # 4. Workspace Read/Write
        def _safe_ws_path(rel: str) -> Path | None:
            p = (WORKSPACE_DIR / (rel or "").lstrip("/")).resolve()
            root = WORKSPACE_DIR.resolve()
            if p != root and root not in p.parents:
                return None
            return p

        def _ws_write(a: dict, _c: dict) -> dict:
            fp = _safe_ws_path(str(a.get("path") or "note.md"))
            if not fp:
                return {"ok": False, "error": "Invalid workspace path"}
            fp.parent.mkdir(parents=True, exist_ok=True)
            fp.write_text(str(a.get("content") or ""), encoding="utf-8")
            return {"ok": True, "path": str(fp.relative_to(WORKSPACE_DIR.resolve())), "bytes": fp.stat().st_size}

        def _ws_read(a: dict, _c: dict) -> dict:
            fp = _safe_ws_path(str(a.get("path") or ""))
            if not fp or not fp.is_file():
                return {"ok": False, "error": "File not found in workspace"}
            return {"ok": True, "content": fp.read_text(encoding="utf-8", errors="ignore")[:8000]}

        self.register("workspace_write", "写文件到 Agent 专属持久化工作区。", {"type": "object", "properties": {"path": {"type": "string"}, "content": {"type": "string"}}, "required": ["path", "content"]}, _ws_write)
        self.register("workspace_read", "读取 Agent 专属工作区文件。", {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}, _ws_read)

        # 5. Long-horizon Goals for Autonomy Heartbeat
        self.register(
            "goal_add",
            "添加一条需要后台自主心跳持续追踪/周期巡检的长期目标或提醒任务。",
            {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "instruction": {"type": "string"},
                    "interval_min": {"type": "integer", "default": 60},
                },
                "required": ["title", "instruction"],
            },
            lambda a, _c: {"ok": True, "goal": self.store.add_goal(str(a.get("title") or ""), str(a.get("instruction") or ""), int(a.get("interval_min") or 60))},
            owner_only=True,
        )
        self.register(
            "goal_list",
            "列出当前的自主追踪/盯梢任务队列。",
            {"type": "object", "properties": {"status": {"type": "string", "default": "active"}}},
            lambda a, _c: {"ok": True, "goals": self.store.list_goals(str(a.get("status") or ""))},
        )
        self.register(
            "goal_complete",
            "将指定 goal_id 标记为已完成（done）。",
            {"type": "object", "properties": {"goal_id": {"type": "string"}, "note": {"type": "string"}}, "required": ["goal_id"]},
            lambda a, _c: {"ok": self.store.update_goal(str(a.get("goal_id") or ""), status="done", last_result=str(a.get("note") or ""), touched=True)},
        )

        # 6. Memory Search (zero-copy read over existing runtime memory + workspace notes)
        def _mem_search(a: dict, _c: dict) -> dict:
            q = str(a.get("query") or "").strip().lower()
            mem_root = Path(self.cfg.memory_dir)
            hits: list[dict] = []
            if mem_root.is_dir() and q:
                toks = [t for t in re.split(r"\s+", q) if t]
                for fp in mem_root.rglob("*.md"):
                    try:
                        txt = fp.read_text(encoding="utf-8", errors="ignore")
                    except Exception:
                        continue
                    score = sum(1 for t in toks if t in txt.lower() or t in fp.name.lower())
                    if score > 0:
                        hits.append({"file": str(fp.relative_to(mem_root)), "score": score, "snippet": txt[:420]})
            hits.sort(key=lambda x: x["score"], reverse=True)
            return {"ok": True, "hits": hits[:5]}

        self.register(
            "memory_search",
            "检索长期记忆库（人设、跨群黑话、群友档案与历史备忘）。",
            {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]},
            _mem_search,
        )

        # 7. External Microservices Direct Bridges (world, bili, douyin, codex draw, qzone)
        self.register(
            "world_where",
            "查询 FM 当前真实世界坐标、城市、作息阶段、当前美食及周边景观。",
            {"type": "object", "properties": {}},
            lambda _a, _c: _http_json(self.cfg.world_url.rstrip("/") + "/state", timeout_s=8.0),
        )
        self.register(
            "bili_hot",
            "拉取 B 站热门视频榜与近期 FM 看过的 B 站视频记录。",
            {"type": "object", "properties": {"limit": {"type": "integer", "default": 5}}},
            lambda a, _c: _http_json(f"{self.cfg.bili_url.rstrip('/')}/hot?limit={min(10, int(a.get('limit') or 5))}", timeout_s=10.0),
        )
        self.register(
            "douyin_hot",
            "拉取抖音近期热门趋势与 FM 看过的短视频记录。",
            {"type": "object", "properties": {"limit": {"type": "integer", "default": 5}}},
            lambda a, _c: _http_json(f"{self.cfg.douyin_url.rstrip('/')}/hot?limit={min(10, int(a.get('limit') or 5))}", timeout_s=10.0),
        )
        self.register(
            "ai_draw",
            "调用 Codex(GPT) 生图引擎绘制图片并返回本地 URL。",
            {
                "type": "object",
                "properties": {"prompt": {"type": "string"}},
                "required": ["prompt"],
            },
            lambda a, _c: _http_json(
                self.cfg.codex_url.rstrip("/") + "/v1/images/generations",
                {"prompt": str(a.get("prompt") or ""), "n": 1, "size": "1024x1024"},
                headers={"Authorization": f"Bearer {self.vault.codex_api_key}"} if self.vault.codex_api_key else None,
                timeout_s=65.0,
            ),
        )
