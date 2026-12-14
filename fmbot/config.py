"""Configuration & credential-isolated vault for FMBot."""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

try:
    import tomllib  # Python 3.11+
except ImportError:  # pragma: no cover
    import tomli as tomllib  # type: ignore

BASE_DIR = Path(os.environ.get("FMBOT_HOME") or Path(__file__).resolve().parent.parent)
DATA_DIR = BASE_DIR / "data"
WORKSPACE_DIR = DATA_DIR / "workspace"
CUSTOM_SKILLS_DIR = DATA_DIR / "custom_skills"
RUNTIME_CFG_FILE = BASE_DIR / "runtime" / "config.json"

# Optional read-only legacy bridge defaults when migrating from fm-cosmobot
LEGACY_TOML = Path(os.environ.get("FMBOT_LEGACY_TOML") or "/opt/fmbot/legacy-runtime/config.toml")
LEGACY_TAVILY_JSON = Path(os.environ.get("FMBOT_LEGACY_TAVILY") or "/opt/fmbot/legacy-runtime/tavily-keys.json")


@dataclass
class CredentialVault:
    """Holds runtime secrets strictly inside the trusted core; never exposed to LLM or sandbox."""

    onebot_token: str = ""
    deepseek_api_key: str = ""
    codex_api_key: str = ""
    weilai_api_key: str = ""
    botcf_api_key: str = ""
    tavily_keys: list[str] = field(default_factory=list)
    service_token: str = ""
    matrix_password: str = ""
    matrix_access_token: str = ""
    fish_api_key: str = ""
    apifuli_api_key: str = ""

    def redact(self, text: str) -> str:
        out = str(text or "")
        for secret in [self.onebot_token, self.deepseek_api_key, self.codex_api_key, self.weilai_api_key, self.botcf_api_key, self.service_token, self.matrix_password, self.matrix_access_token, self.fish_api_key, self.apifuli_api_key, *self.tavily_keys]:
            s = (secret or "").strip()
            if len(s) >= 8 and s in out:
                out = out.replace(s, s[:3] + "***" + s[-2:])
        out = re.sub(r"sk-[A-Za-z0-9]{16,}", "sk-***", out)
        out = re.sub(r"tvly-[A-Za-z0-9_-]{12,}", "tvly-***", out)
        return out


@dataclass
class BotConfig:
    host: str = "172.20.0.1"
    port: int = 18800
    bot_qq: str = ""
    owner_ids: list[str] = field(default_factory=list)
    active_groups: list[str] = field(default_factory=list)
    active_users: list[str] = field(default_factory=list)
    onebot_ws_url: str = "ws://172.20.0.2:3001/"
    onebot_http_url: str = "http://172.20.0.2:3000"
    onebot_enabled: bool = False
    proxy_enabled: bool = True
    proxy_port: int = 18801
    autonomy_enabled: bool = True
    autonomy_interval_sec: int = 900
    require_approval_for_forge: bool = False
    require_approval_for_high_risk: bool = True
    primary_provider: str = "agy"  # agy | deepseek | codex
    agy_model: str = ""
    agy_fast_model: str = ""
    codex_fast_model: str = ""
    deepseek_fast_model: str = ""
    codex_model: str = "gpt-6.2-sol"
    deepseek_model: str = "deepseek-chat"
    apifuli_url: str = "https://apifuli.com/v1"
    apifuli_model: str = ""
    reasoning_effort: str = ""
    agy_url: str = "http://172.20.0.1:18788"
    codex_url: str = "http://172.20.0.1:18787"
    deepseek_url: str = "https://api.deepseek.com"
    world_url: str = "http://172.20.0.1:18791"
    bili_url: str = "http://172.20.0.1:18790"
    douyin_url: str = "http://172.20.0.1:18789"
    domain_url: str = "http://172.20.0.4:8077"
    memory_dir: str = "/opt/fmbot/legacy-runtime/memory"
    humanlike_dir: str = "/opt/fmbot/legacy-runtime/humanlike"
    humanlike_cache_ttl: float = 15.0
    group_gate_enabled: bool = False
    inbound_delete_patterns: list[str] = field(default_factory=list)
    huma_decode_script: str = "/opt/fmbot/legacy-runtime/huma/decode.py"
    matrix_enabled: bool = False
    matrix_homeserver: str = ""
    matrix_user: str = ""
    matrix_bot_id: str = ""
    matrix_device_id: str = "FMBot-Matrix"
    matrix_superusers: list[str] = field(default_factory=list)
    matrix_direct_rooms: list[str] = field(default_factory=list)
    matrix_active_rooms: list[str] = field(default_factory=list)
    matrix_gate_enabled: bool = False
    matrix_qq_bridges: dict[str, str] = field(default_factory=dict)
    fish_url: str = "https://api.fish.audio/v1/tts"
    fish_model: str = "s2.1-pro-free"
    fish_voice: str = "7f92f8afb8ec43bf81429cc1c9199cb1"
    memes_file: str = "/opt/fm-agy-bridge/memes.json"
    legacy_db_path: str = "/opt/fmbot/legacy-runtime/cosmobot.sqlite3"
    legacy_media_root: str = "/opt/fmbot/legacy-runtime"


def load_runtime() -> tuple[BotConfig, CredentialVault]:
    cfg = BotConfig()
    vault = CredentialVault()

    # 1. Read optional legacy runtime TOML for zero-copy inheritance
    if LEGACY_TOML.is_file():
        try:
            raw = tomllib.loads(LEGACY_TOML.read_text(encoding="utf-8", errors="ignore"))
            dq = (raw.get("driver") or {}).get("qq") or {}
            if dq.get("bot_id"):
                cfg.bot_qq = str(dq["bot_id"])
            if dq.get("superusers"):
                cfg.owner_ids = [str(x) for x in dq["superusers"]]
            if dq.get("token"):
                vault.onebot_token = str(dq["token"])
            chat_p = (raw.get("llm") or {}).get("chat_provider") or {}
            ds = chat_p.get("deepseek-flash") or chat_p.get("deepseek-v4-pro") or {}
            if ds.get("api_key"):
                vault.deepseek_api_key = str(ds["api_key"])
            cx = chat_p.get("fm-codex") or {}
            if cx.get("api_key"):
                vault.codex_api_key = str(cx["api_key"])
            dm = (raw.get("driver") or {}).get("matrix") or {}
            if dm.get("homeserver"):
                cfg.matrix_homeserver = str(dm["homeserver"]).rstrip("/")
            if dm.get("login_user"):
                cfg.matrix_user = str(dm["login_user"])
            if dm.get("bot_id"):
                cfg.matrix_bot_id = str(dm["bot_id"])
            elif dm.get("login_user"):
                cfg.matrix_bot_id = str(dm["login_user"])
            if dm.get("superusers"):
                cfg.matrix_superusers = [str(x) for x in dm["superusers"]]
            if dm.get("login_password"):
                vault.matrix_password = str(dm["login_password"])
            if dm.get("login_access_token") or dm.get("access_token"):
                vault.matrix_access_token = str(dm.get("login_access_token") or dm.get("access_token"))
            fish = ((raw.get("llm") or {}).get("audio_provider") or {}).get("fish") or {}
            if fish.get("api_key"):
                vault.fish_api_key = str(fish["api_key"])
            if fish.get("base_url"):
                cfg.fish_url = str(fish["base_url"])
            if fish.get("model"):
                cfg.fish_model = str(fish["model"])
            if fish.get("voice"):
                cfg.fish_voice = str(fish["voice"])
        except Exception:
            pass

    legacy_bridge = Path("/opt/fmbot/legacy-runtime/fm-bridge-config.json")
    if legacy_bridge.is_file():
        try:
            bobj = json.loads(legacy_bridge.read_text(encoding="utf-8", errors="ignore"))
            if isinstance(bobj, dict) and bobj.get("enabled"):
                mrid = str(bobj.get("matrix_room_id") or "").strip()
                qgid = str(bobj.get("qq_group_id") or "").strip()
                if mrid and qgid:
                    cfg.matrix_qq_bridges[mrid] = qgid
        except Exception:
            pass

    if LEGACY_TAVILY_JSON.is_file():
        try:
            obj = json.loads(LEGACY_TAVILY_JSON.read_text(encoding="utf-8", errors="ignore"))
            vault.tavily_keys = [str(k).strip() for k in (obj.get("keys") or []) if str(k).strip()]
        except Exception:
            pass

    # 2. Apply fmbot local runtime/config.json overrides
    if RUNTIME_CFG_FILE.is_file():
        try:
            ov = json.loads(RUNTIME_CFG_FILE.read_text(encoding="utf-8", errors="ignore"))
            if isinstance(ov, dict):
                for fld in cfg.__dataclass_fields__:
                    if fld in ov and ov[fld] is not None:
                        setattr(cfg, fld, ov[fld])
                sec = ov.get("secrets") if isinstance(ov.get("secrets"), dict) else {}
                for sf in ("onebot_token", "deepseek_api_key", "codex_api_key", "weilai_api_key", "botcf_api_key", "service_token", "matrix_password", "matrix_access_token", "fish_api_key", "apifuli_api_key"):
                    if sec.get(sf):
                        setattr(vault, sf, str(sec[sf]))
                if isinstance(sec.get("tavily_keys"), list) and sec["tavily_keys"]:
                    vault.tavily_keys = [str(k) for k in sec["tavily_keys"] if str(k).strip()]
        except Exception:
            pass

    # 3. Environment variable overrides
    if os.environ.get("FMBOT_PORT"):
        cfg.port = int(os.environ["FMBOT_PORT"])
    if os.environ.get("FMBOT_HOST"):
        cfg.host = os.environ["FMBOT_HOST"]
    if os.environ.get("FMBOT_ONEBOT_ENABLED"):
        cfg.onebot_enabled = os.environ["FMBOT_ONEBOT_ENABLED"].lower() in ("1", "true", "yes")
    if os.environ.get("FMBOT_DEEPSEEK_API_KEY"):
        vault.deepseek_api_key = os.environ["FMBOT_DEEPSEEK_API_KEY"]

    for d in (DATA_DIR, WORKSPACE_DIR, CUSTOM_SKILLS_DIR, DATA_DIR / "traces"):
        d.mkdir(parents=True, exist_ok=True)
    return cfg, vault


def save_runtime_overrides(updates: dict) -> None:
    """Persist runtime config overrides (non-secret) cleanly into runtime/config.json."""
    RUNTIME_CFG_FILE.parent.mkdir(parents=True, exist_ok=True)
    cur: dict = {}
    if RUNTIME_CFG_FILE.is_file():
        try:
            obj = json.loads(RUNTIME_CFG_FILE.read_text(encoding="utf-8", errors="ignore"))
            if isinstance(obj, dict):
                cur = obj
        except Exception:
            cur = {}
    cur.update(updates or {})
    tmp = RUNTIME_CFG_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(cur, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(RUNTIME_CFG_FILE)
