"""Provider-bound named models and account quota queries."""
from __future__ import annotations

import json
import re

MODEL_STATE_KEY = "model_catalog:v1"
MODEL_PROVIDERS = ("agy", "codex", "deepseek", "apifuli")
MODEL_SLOTS = ("smart", "fast", "vision")
_VISION_PROBE = (
    "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAABAAAAAQCAIAAACQkWg2AAAAF0lEQVR4nGP4"
    "z8BAEiJN9aiGUQ1DSgMAkPn/Afnh+ngAAAAASUVORK5CYII="
)


def model_state(store):
    raw = store.get_kv(MODEL_STATE_KEY, "{}") if store else "{}"
    state = json.loads(raw)
    return raw, {"profiles": state.get("profiles", {}), "selected": state.get("selected", {})}


def selected_model(store, tier):
    if store is None:
        return None
    _, state = model_state(store)
    return state["profiles"].get(state["selected"].get(tier))


def manage_models(cfg, vault, store, args, fetch=None):
    from .llm import LLMRouter

    raw, state = model_state(store)
    profiles, selected = state["profiles"], state["selected"]
    router = LLMRouter(cfg, vault)
    action = str(args.get("action") or "status")
    name = str(args.get("name") or "").strip()
    slot = str(args.get("slot") or "smart")

    if action in ("codex_bridge_status", "codex_bridge_set"):
        if not vault.codex_api_key or fetch is None:
            return {"ok": False, "error": "Codex 桥凭据未配置。"}
        payload = None
        if action == "codex_bridge_set":
            model = str(args.get("model") or "").strip()
            effort = str(args.get("effort") or "").strip()
            if not model or len(model) > 128 or not model.isprintable() or effort not in ("", "none", "minimal", "low", "medium", "high", "xhigh", "max"):
                return {"ok": False, "error": "请输入有效的 Codex 模型与推理档位。"}
            payload = {"model": model, "effort": effort}
        try:
            result = fetch(cfg.codex_url.rstrip("/") + "/v1/model-config", payload,
                           headers={"Authorization": f"Bearer {vault.codex_api_key}"}, timeout_s=10)
        except (OSError, ValueError):
            return {"ok": False, "error": "Codex 桥未接受模型配置请求。"}
        if not isinstance(result, dict):
            return {"ok": False, "error": "Codex 桥响应格式无效。"}
        models = [{"model": item.get("model") or item.get("id"), "display_name": item.get("display_name") or item.get("name"),
                   "efforts": [e for e in (item.get("efforts") or []) if e in ("minimal", "low", "medium", "high", "xhigh")]}
                  for item in (result.get("available_models") or []) if isinstance(item, dict)]
        return {"ok": bool(result.get("ok")), "model": result.get("model"), "effort": result.get("effort"),
                "available_models": models, "scope": "codex_bridge"}
    if action == "status":
        defaults = {tier: [{"provider": p, "model": model} for p, _, _, model in router._provider_chain(tier)]
                    for tier in MODEL_SLOTS}
        return {"ok": True, **state, "defaults": defaults}
    if action not in {"add", "edit", "delete", "validate", "select", "reset", "switch"}:
        return {"ok": False, "error": "未知模型操作。"}
    if slot not in MODEL_SLOTS:
        return {"ok": False, "error": "档位须为 smart、fast 或 vision。"}
    if action != "reset" and not re.fullmatch(r"[\w.-]{1,48}", name):
        return {"ok": False, "error": "请输入合法的模型名称。"}

    existing = profiles.get(name)
    validation_warning = ""
    if action == "reset":
        if args.get("slot"):
            selected.pop(slot, None)
        else:
            selected.clear()
    elif action == "delete":
        if existing is None or name in selected.values():
            return {"ok": False, "error": "模型不存在，或仍被某个档位使用。"}
        del profiles[name]
    else:
        if action == "add" and existing is not None:
            return {"ok": False, "error": "同名模型已存在。"}
        if action not in ("add", "switch") and existing is None:
            return {"ok": False, "error": "模型不存在。"}
        profile = dict(existing or {})
        if action in ("add", "edit", "switch"):
            for field in ("provider", "model", "vision", "effort"):
                if field in args:
                    profile[field] = args[field]
        provider = profile.get("provider")
        model = str(profile.get("model") or "").strip()
        vision = profile.get("vision", False)
        effort = profile.get("effort") or ""
        if (provider not in MODEL_PROVIDERS or not model or len(model) > 128 or not model.isprintable()
                or type(vision) is not bool or effort not in ("", "none", "minimal", "low", "medium", "high", "xhigh", "max")):
            return {"ok": False, "error": "模型 ID、供应商或选项无效。"}
        if (vision and provider == "deepseek") or (slot == "vision" and action in ("select", "switch") and not vision):
            return {"ok": False, "error": "该模型配置不支持视觉档位。"}
        if name == selected.get("vision") and not vision:
            return {"ok": False, "error": "先取消当前视觉档位再关闭视觉能力。"}
        profile = {"provider": provider, "model": model, "vision": vision, "effort": effort}
        parts = "Reply with OK."
        if vision:
            parts = [{"type": "text", "text": "What is the dominant color in this image? Answer with one English color word."},
                     {"type": "image_url", "image_url": {"url": _VISION_PROBE}}]
        result = router.chat([{"role": "user", "content": parts}], timeout_s=90 if provider == "apifuli" else 12, profile=profile)
        answer = str(result.get("content") or "").strip()
        if not result.get("ok") or not answer or (vision and answer.strip(" .!\n").casefold() != "red"):
            if action != "switch":
                return {"ok": False, "error": "目标模型验证失败，原设置仍在使用。"}
            validation_warning = "目标模型当前验证未通过（可能额度耗尽或上游暂时不可用），已保存选择，实际回复将走接力。"
        if action == "validate":
            return {"ok": True, "model": profile}
        if action in ("select", "switch"):
            selected[slot] = name
        if action != "select":
            profiles[name] = profile
    if not store.compare_and_set_kv(MODEL_STATE_KEY, raw, json.dumps(state, ensure_ascii=False)):
        return {"ok": False, "error": "模型设置已被另一请求更新，请重新查询后再试。"}
    out = {"ok": True, **state}
    if validation_warning:
        out["validation_warning"] = validation_warning
    return out


def account_balance(cfg, vault, target, fetch):
    sources = {
        "deepseek": (cfg.deepseek_url.rstrip("/") + "/user/balance", vault.deepseek_api_key,
                     ("is_available", "balance_infos")),
        "codex": (cfg.codex_url.rstrip("/") + "/v1/codex/quota", vault.codex_api_key,
                  ("plan_type", "rate_limit", "code_review_rate_limit", "credits", "primary", "secondary", "plan", "limits", "available")),
        "tavily": ("https://api.tavily.com/usage", next(iter(vault.tavily_keys), ""), ("account",)),
        "weilai": ("https://weilai.uk/v1/usage", vault.weilai_api_key,
                   ("balance", "quota", "used", "remaining", "total_usage", "total_granted", "total_available", "unit", "isValid", "planName", "data")),
        "botcf": ("https://botcf.com/v1/user/balance", vault.botcf_api_key,
                  ("balance", "quota", "remaining", "unit", "success", "total", "used", "data")),
    }
    if target != "all" and target not in sources:
        return {"ok": False, "error": "未知余额渠道。"}
    output = {}
    for provider in sources if target == "all" else (target,):
        url, key, fields = sources[provider]
        if not key:
            output[provider] = {"ok": False, "error": "未配置凭据。"}
            continue
        try:
            data = fetch(url, headers={"Authorization": f"Bearer {key}"}, timeout_s=8)
            if not isinstance(data, dict):
                raise ValueError("invalid quota response")
            filtered = {field: data[field] for field in fields if field in data}
            usage = _clean_usage(filtered)
            if provider == "codex" and isinstance(data.get("fields"), list):
                usage["windows"] = []
                for entry in data["fields"]:
                    if not isinstance(entry, (list, tuple)) or len(entry) != 2:
                        continue
                    label, detail = entry
                    if not isinstance(label, str) or not re.fullmatch(r"(?:短周期|长周期|\d+ (?:天|小时|分钟))", label):
                        continue
                    if not isinstance(detail, str):
                        continue
                    match = re.match(r"剩余 ([0-9]+(?:\.[0-9]+)?)%", detail)
                    if not match or not 0 <= float(match[1]) <= 100:
                        continue
                    window = {"window": label, "remaining_percent": float(match[1])}
                    reset = re.search(r"，(\d{2}-\d{2} \d{2}:\d{2}) 重置（北京时间）$", detail)
                    if reset:
                        window["reset_beijing"] = reset[1]
                    usage["windows"].append(window)
            if provider == "tavily" and isinstance(filtered.get("account"), dict):
                account = filtered["account"]
                usage["account"] = _clean_usage({k: account[k] for k in ("plan_usage", "plan_limit", "paygo_usage", "paygo_limit") if k in account})
            output[provider] = {"ok": bool(usage), "usage": usage}
        except (OSError, ValueError, TypeError):
            output[provider] = {"ok": False, "error": "余额或配额接口暂不可用。"}
    return {"ok": any(item["ok"] for item in output.values()), "providers": output}


def format_codex_quota(result):
    provider = result.get("providers", {}).get("codex", {})
    windows = provider.get("usage", {}).get("windows") or []
    if not provider.get("ok") or not windows:
        return "Codex 额度暂时查不到。"
    lines = ["Codex 额度"]
    for window in windows:
        line = f"{window['window']}剩余 {window['remaining_percent']:g}%"
        if reset := window.get("reset_beijing"):
            line += f"，{reset} 重置（北京时间）"
        lines.append(line)
    return "\n".join(lines)


def _clean_usage(value):
    if isinstance(value, dict):
        return {k: _clean_usage(v) for k, v in value.items()
                if re.fullmatch(r"(?:balance_infos|[a-z_]*(?:limit|usage|balance|quota|used|remaining|reset|window|credits|available|enabled|percent|time|seconds|granted)[a-z_]*|account|data|primary|secondary|plan|plan_type|currency|unit|isValid|planName|success|total)", k)}
    if isinstance(value, list):
        return [_clean_usage(item) for item in value[:20]]
    if isinstance(value, (bool, int, float)) or value is None:
        return value
    if isinstance(value, str) and re.fullmatch(r"(?:[0-9 .:%TZ+-]{1,48}|[A-Za-z]{2,12})", value):
        return value
    return None
