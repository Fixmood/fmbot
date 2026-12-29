"""Unified LLM client with native OpenAI tool_calls & multi-provider failover."""
from __future__ import annotations

import json
import re
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from .config import BotConfig, CredentialVault
from .model_management import selected_model


def is_quota_error(text: str) -> bool:
    raw = text or ""
    low = raw.lower()
    if re.search(
        r"(?:http|status|code|error|rate|too\s*many|resource|quota)[^\n]{0,24}\b429\b|\b429\s*(?:too\s*many|rate|limit|error|exhausted)",
        low,
    ):
        return True
    return any(k in low for k in ("quota reached", "resource_exhausted", "rate limit", "too many requests", "insufficient_quota"))



_PROVIDER_ERROR_RE = re.compile(
    r"FAILED_PRECONDITION|User location is not supported|RESOURCE_EXHAUSTED"
    r"|PERMISSION_DENIED|UNAUTHENTICATED|model is not supported"
    r"|^\s*⚠.*\(code\s*\d+\)",
    re.I,
)


def is_provider_error_content(text: str) -> bool:
    """Upstream bridges sometimes return HTTP 200 with the raw provider
    error as assistant content (e.g. Gemini region rejection). Treat short
    error-looking content as a provider failure so the relay chain runs."""
    t = (text or "").strip()
    if not t or len(t) > 400:
        return False
    return bool(_PROVIDER_ERROR_RE.search(t))

_QUOTA_WARNING_LINE_RE = re.compile(
    r"(?im)^[^\n]*(?:individual\s+quota\s+reached|please\s+upgrade\s+your\s+subscription"
    r"|upgrade\s+your\s+subscription\s+to\s+increase\s+your\s+limits"
    r"|quota\s+reached[^\n]*resets?\s+in\s+\d|resets?\s+in\s+\d+h\d+m\d+s)[^\n]*\n?"
)


def strip_quota_warning(text: str) -> tuple[str, bool]:
    """Strip provider quota-warning lines; keep tool calls and real content."""
    raw = text or ""
    cleaned, n = _QUOTA_WARNING_LINE_RE.subn("", raw)
    if not n:
        return raw, False
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    return cleaned, True


def _normalize_json_tool_calls(content: str) -> tuple[str, list[dict]]:
    """Extract structured tool calls when a bridge returns inline JSON or [[TOOL_CALL:...]] blocks."""
    calls: list[dict] = []
    txt = (content or "").strip()

    # 1) Legacy/bridge [[TOOL_CALL:{...}]]
    for idx, m in enumerate(re.finditer(r"\[\[TOOL_CALL:(\{[\s\S]*?\})\]\]", txt), 1):
        try:
            obj = json.loads(m.group(1))
            name = str(obj.get("name") or "").strip()
            args = obj.get("arguments") or {}
            if isinstance(args, str):
                args = json.loads(args)
            if name:
                calls.append({"id": f"call_{idx}", "name": name, "arguments": args if isinstance(args, dict) else {}})
        except Exception:
            pass
    if calls:
        cleaned = re.sub(r"\[\[TOOL_CALL:\{[\s\S]*?\}\]\]", "", txt).strip()
        return cleaned, calls

    # 2) Explicit JSON tool_call object
    m_obj = re.match(r"^```(?:json)?\s*(\{[\s\S]*\})\s*```$", txt)
    cand = m_obj.group(1) if m_obj else txt
    if cand.startswith("{") and '"tool_call"' in cand:
        try:
            obj = json.loads(cand)
            tc = obj.get("tool_call")
            if isinstance(tc, dict) and tc.get("name"):
                args = tc.get("arguments") or {}
                if isinstance(args, str):
                    args = json.loads(args)
                return "", [{"id": "call_1", "name": str(tc["name"]), "arguments": args if isinstance(args, dict) else {}}]
        except Exception:
            pass
    return txt, []


def _sanitize_messages_for_provider(messages: list[dict], pname: str) -> list[dict]:
    if pname in ("agy", "codex", "apifuli"):
        return messages
    out: list[dict] = []
    for m in messages:
        c = m.get("content")
        if isinstance(c, list):
            txts = [str(p.get("text") or "") for p in c if isinstance(p, dict) and p.get("type") == "text"]
            n_img = sum(1 for p in c if isinstance(p, dict) and p.get("type") in ("image_url", "input_image"))
            merged = " ".join(t for t in txts if t).strip()
            if n_img:
                merged = (merged + f" [附带 {n_img} 张图片]").strip()
            m2 = dict(m)
            m2["content"] = merged
            out.append(m2)
        else:
            out.append(m)
    return out


def apifuli_settings(cfg=None, vault=None):
    import os
    key = (getattr(vault, "apifuli_api_key", "") or "").strip()
    model = (getattr(cfg, "apifuli_model", "") or "").strip()
    try:
        obj = json.loads(open(os.environ.get("APIFULI_CFG_FILE", "/opt/fm-admin/data/apifuli.json"), encoding="utf-8").read())
        if isinstance(obj, dict):
            key = str(obj.get("api_key") or "").strip() or key
            model = str(obj.get("model") or "").strip() or model
    except Exception:
        pass
    return key, model


class LLMRouter:
    def __init__(self, cfg: BotConfig, vault: CredentialVault, store=None):
        self.cfg = cfg
        self.vault = vault
        self.store = store

    def _provider_chain(self, tier: str = "smart") -> list[tuple[str, str, str, str]]:
        # (name, url, api_key, model)
        ds_model = (getattr(self.cfg, "deepseek_model", "") or "").strip() or "deepseek-chat"
        agy_override = (getattr(self.cfg, "agy_model", "") or "").strip()
        if agy_override:
            agy_model = agy_override
        elif tier == "fast":
            agy_model = "gemini-4-hydrogen-low"
        elif tier == "deep":
            agy_model = "gemini-4-neon-high"
        else:
            agy_model = "gemini-4-neon-medium"
        codex_model = (getattr(self.cfg, "codex_model", "") or "").strip() or BotConfig.codex_model
        if tier == "fast":
            fast_override = (self.cfg.agy_fast_model or "").strip()
            if fast_override:
                agy_model = fast_override
            elif agy_model.endswith("-medium"):
                agy_model = agy_model[:-len("-medium")] + "-low"
            elif agy_model.endswith("-high"):
                agy_model = agy_model[:-len("-high")] + "-low"
            codex_model = (self.cfg.codex_fast_model or "").strip() or codex_model
            ds_model = (self.cfg.deepseek_fast_model or "").strip() or ds_model
        elif tier == "deep":
            if agy_model.endswith("-medium"):
                agy_model = agy_model[:-len("-medium")] + "-high"
            elif agy_model.endswith("-low"):
                agy_model = agy_model[:-len("-low")] + "-high"
        chain_map = {
            "agy": [
                ("agy", self.cfg.agy_url.rstrip("/") + "/v1/chat/completions", "", agy_model),
                ("codex", self.cfg.codex_url.rstrip("/") + "/v1/chat/completions", self.vault.codex_api_key, codex_model),
                ("deepseek", self.cfg.deepseek_url.rstrip("/") + "/v1/chat/completions", self.vault.deepseek_api_key, ds_model),
            ],
            "deepseek": [
                ("deepseek", self.cfg.deepseek_url.rstrip("/") + "/v1/chat/completions", self.vault.deepseek_api_key, ds_model),
                ("codex", self.cfg.codex_url.rstrip("/") + "/v1/chat/completions", self.vault.codex_api_key, codex_model),
                ("agy", self.cfg.agy_url.rstrip("/") + "/v1/chat/completions", "", agy_model),
            ],
            "codex": [
                ("codex", self.cfg.codex_url.rstrip("/") + "/v1/chat/completions", self.vault.codex_api_key, codex_model),
                ("deepseek", self.cfg.deepseek_url.rstrip("/") + "/v1/chat/completions", self.vault.deepseek_api_key, ds_model),
                ("agy", self.cfg.agy_url.rstrip("/") + "/v1/chat/completions", "", agy_model),
            ],
        }
        chain = chain_map.get(self.cfg.primary_provider, chain_map["agy"])
        _ak, _am = apifuli_settings(self.cfg, self.vault)
        if _ak and _am:
            entry = ("apifuli", self.cfg.apifuli_url.rstrip("/") + "/chat/completions", _ak, _am)
            if self.cfg.primary_provider == "apifuli":
                chain = [entry] + chain
            else:
                # 接力顺序：Gemini -> apifuli(免费) -> Codex -> DeepSeek
                if chain and chain[0][0] == "agy":
                    idx = 1
                else:
                    idx = next((i for i, r in enumerate(chain) if r[0] == "deepseek"), len(chain))
                chain = chain[:idx] + [entry] + chain[idx:]
        if tier == "vision":
            chain = [entry for entry in chain if entry[0] in ("agy", "apifuli", "codex")]
        return [(n, u, k, m) for (n, u, k, m) in chain if n == "agy" or k]

    def _chat_routes(self, tier, profile):
        selected = profile if profile is not None else selected_model(self.store, tier)
        if profile is None and tier == "deep" and not selected:
            base_smart = selected_model(self.store, "smart")
            if base_smart:
                sel_m = str(base_smart.get("model") or "")
                if base_smart.get("provider") == "agy":
                    if sel_m.endswith("-medium"):
                        sel_m = sel_m[:-len("-medium")] + "-high"
                    elif sel_m.endswith("-low"):
                        sel_m = sel_m[:-len("-low")] + "-high"
                    selected = {**base_smart, "model": sel_m, "effort": "high"}
                else:
                    selected = {**base_smart, "effort": "high"}
        chain = self._provider_chain(tier)
        if selected:
            provider = selected["provider"]
            target = next((row for row in chain if row[0] == provider), None)
            if target:
                chain = [(*target[:3], selected["model"])] + [
                    row for row in chain if row[0] != provider
                ]
            if profile is not None and not target:
                return [], {}
            if profile is not None:
                return chain[:1], selected
            if target:
                return chain, selected
        return chain, {}

    def chat(
        self,
        messages: list[dict],
        tools: list[dict] | None = None,
        tier: str = "smart",
        timeout_s: float = 75.0,
        *, profile: dict | None = None,
    ) -> dict:
        errors: list[str] = []
        routes, chosen = self._chat_routes(tier, profile)
        for index, (pname, url, api_key, model) in enumerate(routes):
            payload: dict = {
                "model": model,
                "messages": _sanitize_messages_for_provider(messages, pname),
                "temperature": 0.4 if tier in ("smart", "deep") else 0.2,
                "stream": False,
            }
            effort = (chosen.get("effort") if chosen.get("provider") == pname else None) or (self.cfg.reasoning_effort or "").strip()
            if pname == "apifuli" and effort in ("none", "minimal"):
                effort = "low"  # astra 不支持 none/minimal
            if pname in ("codex", "apifuli") and effort:
                payload["reasoning_effort"] = effort
            if tools:
                payload["tools"] = tools
                payload["tool_choice"] = "auto"
            headers = {"Content-Type": "application/json"}
            if pname == "agy":
                # Keep scope, RAG and the exact tool list under the local Agent.
                headers["X-FM-Raw"] = "1"
            if pname == "apifuli":
                headers["User-Agent"] = "OpenAI/Python 1.58.1"  # Cloudflare 拦 Python-urllib UA(403/1010)
            if api_key:
                headers["Authorization"] = f"Bearer {api_key}"
            req = Request(url, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"), headers=headers, method="POST")
            try:
                with urlopen(req, timeout=timeout_s) as resp:
                    raw = json.loads(resp.read().decode("utf-8", errors="replace"))
                msg = (((raw.get("choices") or [{}])[0]).get("message") or {})
                content = str(msg.get("content") or "")
                raw_tcs = msg.get("tool_calls") or []
                parsed_tcs: list[dict] = []
                if isinstance(raw_tcs, list) and raw_tcs:
                    for i, tc in enumerate(raw_tcs, 1):
                        fn = tc.get("function") if isinstance(tc, dict) else {}
                        name = str((fn or {}).get("name") or "").strip()
                        raw_args = (fn or {}).get("arguments")
                        try:
                            args = json.loads(raw_args) if isinstance(raw_args, str) else (raw_args or {})
                        except Exception:
                            args = {}
                        if name:
                            parsed_tcs.append({
                                "id": str(tc.get("id") or f"call_{i}"),
                                "name": name,
                                "arguments": args if isinstance(args, dict) else {},
                            })
                if not parsed_tcs and content:
                    clean_content, inline_calls = _normalize_json_tool_calls(content)
                    if inline_calls:
                        names = {item["function"]["name"] for item in tools or ()}
                        content = clean_content
                        parsed_tcs = [call for call in inline_calls if call["name"] in names]
                content, _qw = strip_quota_warning(content)
                if _qw and not parsed_tcs and len(content) < 500:
                    errors.append(f"{pname}: quota warning stripped; relaying")
                    continue
                if not parsed_tcs and is_provider_error_content(content):
                    errors.append(f"{pname}: provider error content; relaying: {content[:160]}")
                    continue
                meta = raw.get("fm_actual") if isinstance(raw.get("fm_actual"), dict) else {}
                tier = str(meta.get("tier") or "")
                actual_model = str(meta.get("actual_model") or raw.get("model") or model)
                actual_provider = {"acc1": "agy", "acc2": "agy", "codex": "codex", "deepseek": "deepseek", "apifuli": "apifuli"}.get(tier, pname)
                relay = bool(meta.get("relay")) or actual_provider != pname
                provider = f"{actual_provider}:{actual_model}" + ("·接力" if relay else "")
                return {
                    "ok": True,
                    "provider": provider,
                    "actual_provider": actual_provider,
                    "actual_model": actual_model,
                    "requested_provider": pname,
                    "requested_model": model,
                    "relay": relay,
                    "content": content,
                    "tool_calls": parsed_tcs,
                }
            except HTTPError as he:
                body = ""
                try:
                    body = he.read().decode("utf-8", errors="replace")[:300]
                except Exception:
                    pass
                if (profile is None and pname == "codex" and chosen.get("provider") != "codex"
                        and model != "fm-codex" and he.code == 400 and "unknown model" in body.casefold()):
                    routes.insert(index + 1, (pname, url, api_key, "fm-codex"))
                errors.append(f"{pname}: HTTP {he.code} {body}")
            except (URLError, Exception) as exc:
                errors.append(f"{pname}: {exc}")

        return {"ok": False, "provider": "none", "content": "", "tool_calls": [], "error": " | ".join(errors)}
