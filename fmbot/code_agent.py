"""Cloud Coding Agent Bridge: project workspaces + Codex / Agy CLI execution + approval gates."""
from __future__ import annotations

import json
import os
import pwd
import re
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from .config import BotConfig
from .store import StateStore

PROJECTS_ROOT = Path("/opt/fm-projects")
CODEX_BIN = "/usr/local/bin/codex"
AGY_BIN = "/usr/local/bin/agy"
CODEX_PROXY = os.environ.get("FM_CODEX_PROXY", "http://172.20.0.1:7891")
AGY_PROXY = os.environ.get("FM_AGY_PROXY", "http://172.20.0.1:7890")
KV_KEY = "code_projects_state"

_SLUG_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$")
_SAFE_URL_RE = re.compile(r"^https?://[A-Za-z0-9._:/@%+-]+$")
_FORBIDDEN_ROOTS = {
    Path("/"),
    Path("/etc"),
    Path("/root"),
    Path("/var"),
    Path("/usr"),
    Path("/bin"),
    Path("/sbin"),
    Path("/boot"),
    Path("/dev"),
    Path("/proc"),
    Path("/sys"),
}
_SAFE_REGISTERED_EXTRAS = (
    Path("/opt/fmbot"),
    Path("/opt/fm-cosmobot/source"),
)
_RESTART_ALLOWLIST = {"fmbot.service", "fm-admin"}


def _detect_codex_home() -> str:
    """Sync Pro-authenticated auth.json into a 0755 codex_home so Linux bwrap sandbox works cleanly."""
    import shutil
    bot_home = Path("/opt/fmbot/data/codex_home")
    src_auth = Path("/var/lib/fm-codex/.codex/auth.json")
    if src_auth.is_file():
        try:
            bot_home.mkdir(parents=True, exist_ok=True)
            os.chmod(bot_home, 0o755)
            dst_auth = bot_home / "auth.json"
            if (not dst_auth.exists()) or src_auth.stat().st_mtime > dst_auth.stat().st_mtime:
                shutil.copy2(src_auth, dst_auth)
                os.chmod(dst_auth, 0o600)
            return str(bot_home)
        except Exception:
            pass
    for cand in (bot_home, Path("/var/lib/fm-codex/.codex"), Path.home() / ".codex"):
        if (cand / "auth.json").is_file():
            return str(cand)
    return str(Path.home() / ".codex")


def _slugify(raw: str) -> str:
    s = re.sub(r"[^a-zA-Z0-9._-]+", "-", (raw or "").strip()).strip("-.")
    return s[:64] if s else "project"


def is_safe_project_path(target: Path, projects_root: Path = PROJECTS_ROOT) -> bool:
    """Allow only subdirectories inside PROJECTS_ROOT or explicit safe repo roots."""
    try:
        rp = target.resolve()
        pr = projects_root.resolve()
    except Exception:
        return False
    if rp in _FORBIDDEN_ROOTS or rp == pr:
        return False
    if rp.is_relative_to(pr):
        return True
    for allowed in _SAFE_REGISTERED_EXTRAS:
        try:
            if rp == allowed.resolve():
                return True
        except Exception:
            continue
    return False


def parse_codex_jsonl(stdout_text: str) -> tuple[str, str, str]:
    """Parse `codex exec --json` output into (thread_id, answer, error_msg)."""
    thread_id = ""
    messages: list[str] = []
    error_msg = ""
    for line in (stdout_text or "").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            evt = json.loads(line)
        except Exception:
            continue
        etype = str(evt.get("type") or "")
        if etype == "thread.started" and evt.get("thread_id"):
            thread_id = str(evt["thread_id"]).strip()
        elif etype == "item.completed":
            item = evt.get("item") if isinstance(evt.get("item"), dict) else {}
            itype = str(item.get("type") or "")
            if itype == "agent_message" and item.get("text"):
                messages.append(str(item["text"]).strip())
            elif itype == "error" and item.get("message"):
                error_msg = str(item["message"]).strip()
        elif etype == "turn.failed":
            err = evt.get("error") if isinstance(evt.get("error"), dict) else {}
            error_msg = str(err.get("message") or evt.get("message") or error_msg or "turn failed").strip()
        elif etype == "error" and evt.get("message"):
            error_msg = str(evt["message"]).strip()
    answer = messages[-1] if messages else ""
    return thread_id, answer, error_msg


def parse_agy_json(stdout_text: str) -> tuple[str, str, str]:
    """Parse `agy -p --output-format json` output into (conversation_id, answer, error_msg)."""
    conv_id = ""
    answer = ""
    error_msg = ""
    for line in reversed((stdout_text or "").splitlines()):
        s = line.strip()
        if not s.startswith("{"):
            continue
        try:
            obj = json.loads(s)
        except Exception:
            continue
        if isinstance(obj, dict) and ("response" in obj or "conversation_id" in obj or "status" in obj):
            conv_id = str(obj.get("conversation_id") or "").strip()
            answer = str(obj.get("response") or "").strip()
            st = str(obj.get("status") or "").upper()
            if st and st != "SUCCESS" and not answer:
                error_msg = str(obj.get("error") or st)
            return conv_id, answer, error_msg
    return conv_id, answer or (stdout_text or "").strip(), error_msg


class CodeProjectManager:
    """Manages whitelisted cloud project workspaces and drives Codex / Agy CLIs safely."""

    def __init__(self, cfg: BotConfig, store: StateStore, projects_root: Path | None = None):
        self.cfg = cfg
        self.store = store
        self.projects_root = Path(projects_root or PROJECTS_ROOT)
        try:
            self.projects_root.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        self._proc_lock = threading.Lock()
        self._active_proc: subprocess.Popen[str] | None = None
        self._active_label: str = ""
        self._ensure_defaults()

    def _load_state(self) -> dict[str, Any]:
        raw = self.store.get_kv(KV_KEY)
        if raw:
            try:
                obj = json.loads(raw)
                if isinstance(obj, dict):
                    obj.setdefault("projects", {})
                    obj.setdefault("active_project", "")
                    return obj
            except Exception:
                pass
        return {"active_project": "", "projects": {}}

    def _save_state(self, state: dict[str, Any]) -> None:
        self.store.set_kv(KV_KEY, json.dumps(state, ensure_ascii=False))

    def _ensure_defaults(self) -> None:
        st = self._load_state()
        projs = st["projects"]
        changed = False
        # Auto-discover existing directories under projects_root
        if self.projects_root.is_dir():
            for child in sorted(self.projects_root.iterdir()):
                if child.is_dir() and not child.name.startswith(".") and child.name not in projs:
                    projs[child.name] = {
                        "name": child.name,
                        "path": str(child.resolve()),
                        "created_at": time.time(),
                        "codex_thread_id": "",
                        "agy_conversation_id": "",
                    }
                    changed = True
        for fixed_name, fixed_dir in (("fmbot", Path("/opt/fmbot")), ("fm-admin", Path("/opt/fm-cosmobot/source"))):
            if fixed_dir.is_dir() and fixed_name not in projs and is_safe_project_path(fixed_dir, self.projects_root):
                projs[fixed_name] = {
                    "name": fixed_name,
                    "path": str(fixed_dir.resolve()),
                    "created_at": time.time(),
                    "codex_thread_id": "",
                    "agy_conversation_id": "",
                }
                changed = True
        if changed:
            self._save_state(st)

    def _git_snapshot(self, proj_dir: Path) -> tuple[str, str]:
        if not (proj_dir / ".git").exists():
            return "(非 Git 仓库)", ""
        try:
            st_r = subprocess.run(["git", "status", "--short"], cwd=str(proj_dir), capture_output=True, text=True, timeout=6)
            df_r = subprocess.run(["git", "diff", "--stat"], cwd=str(proj_dir), capture_output=True, text=True, timeout=6)
            return st_r.stdout.strip() or "(工作区干净)", df_r.stdout.strip()
        except Exception as exc:
            return f"(git 查询失败: {exc})", ""

    def manage(self, action: str, name: str = "", repo_url: str = "", path: str = "") -> dict[str, Any]:
        act = (action or "list").strip().lower()
        st = self._load_state()
        projs: dict[str, dict[str, Any]] = st["projects"]

        if act == "list":
            items = []
            for pname, info in sorted(projs.items()):
                pdir = Path(str(info.get("path") or ""))
                items.append({
                    "name": pname,
                    "path": str(pdir),
                    "exists": pdir.is_dir(),
                    "is_active": pname == st.get("active_project"),
                    "has_git": (pdir / ".git").exists() if pdir.is_dir() else False,
                    "has_codex_session": bool(info.get("codex_thread_id")),
                    "has_agy_session": bool(info.get("agy_conversation_id")),
                })
            return {"ok": True, "active_project": st.get("active_project") or "", "projects_root": str(self.projects_root), "projects": items}

        if act == "use":
            key = (name or "").strip()
            if not key or key not in projs:
                return {"ok": False, "error": f"未找到项目 `{key}`，可用项目：{', '.join(sorted(projs)) or '无'}"}
            st["active_project"] = key
            self._save_state(st)
            return {"ok": True, "active_project": key, "path": projs[key]["path"]}

        if act == "create":
            slug = _slugify(name)
            if not _SLUG_RE.match(slug):
                return {"ok": False, "error": f"非法项目名：{name}"}
            target = (self.projects_root / slug).resolve()
            if not is_safe_project_path(target, self.projects_root):
                return {"ok": False, "error": "目标路径不在沙箱项目根目录内"}
            target.mkdir(parents=True, exist_ok=True)
            if not (target / ".git").exists():
                subprocess.run(["git", "init"], cwd=str(target), capture_output=True, text=True, timeout=10)
            readme = target / "README.md"
            if not readme.exists():
                readme.write_text(f"# {slug}\n\nCreated via FMBot Cloud Workspace.\n", encoding="utf-8")
            projs[slug] = {
                "name": slug,
                "path": str(target),
                "created_at": time.time(),
                "codex_thread_id": "",
                "agy_conversation_id": "",
            }
            st["active_project"] = slug
            self._save_state(st)
            return {"ok": True, "created": True, "active_project": slug, "path": str(target)}

        if act == "clone":
            url = (repo_url or "").strip()
            if not _SAFE_URL_RE.match(url):
                return {"ok": False, "error": "仅支持标准 http(s):// Git 仓库地址"}
            guessed = url.rstrip("/").rsplit("/", 1)[-1].removesuffix(".git")
            slug = _slugify(name or guessed)
            target = (self.projects_root / slug).resolve()
            if not is_safe_project_path(target, self.projects_root):
                return {"ok": False, "error": "目标路径不在项目根目录内"}
            if target.exists() and any(target.iterdir()):
                return {"ok": False, "error": f"目录 `{target}` 已存在且非空，请换个项目名或直接 `use`"}
            env = os.environ.copy()
            env.setdefault("HTTPS_PROXY", CODEX_PROXY)
            env.setdefault("HTTP_PROXY", CODEX_PROXY)
            r = subprocess.run(["git", "clone", "--depth", "1", url, str(target)], capture_output=True, text=True, timeout=90, env=env)
            if r.returncode != 0:
                return {"ok": False, "error": f"git clone 失败: {(r.stderr or r.stdout)[-400:]}"}
            projs[slug] = {
                "name": slug,
                "path": str(target),
                "repo_url": url,
                "created_at": time.time(),
                "codex_thread_id": "",
                "agy_conversation_id": "",
            }
            st["active_project"] = slug
            self._save_state(st)
            return {"ok": True, "cloned": True, "active_project": slug, "path": str(target)}

        if act == "register":
            raw_p = Path((path or "").strip())
            if not raw_p.is_dir() or not is_safe_project_path(raw_p, self.projects_root):
                return {"ok": False, "error": "路径不存在或不在允许登记的白名单安全目录范围内"}
            slug = _slugify(name or raw_p.name)
            projs[slug] = {
                "name": slug,
                "path": str(raw_p.resolve()),
                "created_at": time.time(),
                "codex_thread_id": "",
                "agy_conversation_id": "",
            }
            st["active_project"] = slug
            self._save_state(st)
            return {"ok": True, "registered": True, "active_project": slug, "path": str(raw_p.resolve())}

        if act == "new_session":
            key = (name or st.get("active_project") or "").strip()
            if not key or key not in projs:
                return {"ok": False, "error": f"未找到项目 `{key}`"}
            projs[key]["codex_thread_id"] = ""
            projs[key]["agy_conversation_id"] = ""
            self._save_state(st)
            return {"ok": True, "project": key, "session_cleared": True}

        return {"ok": False, "error": f"未知 action: {act}"}

    def stop_active(self) -> dict[str, Any]:
        with self._proc_lock:
            proc = self._active_proc
            label = self._active_label
        if proc is None or proc.poll() is not None:
            return {"ok": False, "error": "当前没有运行中的编程任务"}
        try:
            proc.terminate()
            try:
                proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                proc.kill()
            return {"ok": True, "stopped": label}
        except Exception as exc:
            return {"ok": False, "error": f"停止失败: {exc}"}

    def _run_subprocess(self, cmd: list[str], cwd: Path, env: dict[str, str], stdin_text: str | None, timeout_s: int, label: str) -> tuple[int, str, str, bool]:
        with self._proc_lock:
            if self._active_proc is not None and self._active_proc.poll() is None:
                return -1, "", f"已有编程任务正在运行（{self._active_label}），请等待或发送 /stop 中止", False
            proc = subprocess.Popen(
                cmd,
                cwd=str(cwd),
                env=env,
                stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            self._active_proc = proc
            self._active_label = label
        try:
            out, err = proc.communicate(input=stdin_text, timeout=max(15, int(timeout_s)))
            return int(proc.returncode or 0), out or "", err or "", False
        except subprocess.TimeoutExpired:
            proc.kill()
            out, err = proc.communicate()
            return -2, out or "", err or "", True
        finally:
            with self._proc_lock:
                if self._active_proc is proc:
                    self._active_proc = None
                    self._active_label = ""

    def run_task(
        self,
        prompt: str,
        project: str = "",
        engine: str = "codex",
        mode: str = "edit",
        new_session: bool = False,
        timeout_s: int = 240,
        image_paths: list[str] | None = None,
    ) -> dict[str, Any]:
        st = self._load_state()
        projs = st["projects"]
        key = (project or st.get("active_project") or "").strip()
        if not key or key not in projs:
            return {"ok": False, "error": f"尚未选定或找到项目 `{key}`，请先调用 project_manage(action='list'|'create'|'use')。"}
        info = projs[key]
        proj_dir = Path(str(info.get("path") or ""))
        if not proj_dir.is_dir() or not is_safe_project_path(proj_dir, self.projects_root):
            return {"ok": False, "error": f"项目目录无效或越界：{proj_dir}"}

        eng = (engine or "codex").strip().lower()
        if eng not in ("codex", "agy"):
            return {"ok": False, "error": f"不支持的引擎 `{eng}`，仅支持 `codex` 或 `agy`"}

        t0 = time.time()
        clean_prompt = (prompt or "").strip()
        if not clean_prompt and mode != "review":
            return {"ok": False, "error": "指令不能为空"}

        if eng == "codex":
            env = os.environ.copy()
            env["CODEX_HOME"] = _detect_codex_home()
            env["HTTPS_PROXY"] = CODEX_PROXY
            env["HTTP_PROXY"] = CODEX_PROXY
            env["NO_PROXY"] = "localhost,127.0.0.1,172.20.0.1"
            env.pop("OPENAI_API_KEY", None)
            env.pop("FM_CODEX_TOKEN", None)

            tid = "" if new_session else str(info.get("codex_thread_id") or "").strip()
            img_flags: list[str] = []
            for ip in (image_paths or [])[:3]:
                if Path(ip).is_file():
                    img_flags.extend(["-i", str(Path(ip).resolve())])

            if mode == "review":
                cmd = [CODEX_BIN, "-a", "never", "--disable", "shell_snapshot", "exec", "review", "--uncommitted"]
                if clean_prompt:
                    cmd.append(clean_prompt)
                rc, out, err, timed_out = self._run_subprocess(cmd, proj_dir, env, None, timeout_s, f"codex:review:{key}")
                new_tid, ans, err_msg = tid, (out or "").strip(), (err or "").strip()
            elif tid:
                sbx = "read-only" if mode == "plan" else "workspace-write"
                cmd = [CODEX_BIN, "-a", "never", "-s", sbx, "-C", str(proj_dir), "--disable", "shell_snapshot", "exec", "resume", tid, "--skip-git-repo-check", "--json", *img_flags, "-"]
                rc, out, err, timed_out = self._run_subprocess(cmd, proj_dir, env, clean_prompt, timeout_s, f"codex:resume:{key}")
                new_tid, ans, err_msg = parse_codex_jsonl(out)
            else:
                sbx = "read-only" if mode == "plan" else "workspace-write"
                cmd = [CODEX_BIN, "-a", "never", "--disable", "shell_snapshot", "exec", "-C", str(proj_dir), "-s", sbx, "--skip-git-repo-check", "--json", *img_flags, "-"]
                rc, out, err, timed_out = self._run_subprocess(cmd, proj_dir, env, clean_prompt, timeout_s, f"codex:exec:{key}")
                new_tid, ans, err_msg = parse_codex_jsonl(out)

            if new_tid:
                info["codex_thread_id"] = new_tid
                st["active_project"] = key
                self._save_state(st)
            if timed_out:
                return {"ok": False, "error": f"codex 执行超时（>{timeout_s}s）", "project": key, "thread_id": new_tid}
            if rc != 0 and not ans:
                return {"ok": False, "error": err_msg or err[-500:] or f"codex 退出码 {rc}", "project": key}

            g_status, g_diff = self._git_snapshot(proj_dir)
            return {
                "ok": True,
                "engine": "codex",
                "project": key,
                "path": str(proj_dir),
                "session_id": new_tid or tid,
                "reply": ans or "(已完成，无文本输出)",
                "git_status": g_status,
                "git_diff_stat": g_diff,
                "duration_ms": int((time.time() - t0) * 1000),
            }

        # eng == "agy"
        env = os.environ.copy()
        if not env.get("HOME"):
            env["HOME"] = pwd.getpwuid(os.geteuid()).pw_dir
        env["HTTPS_PROXY"] = AGY_PROXY
        env["HTTP_PROXY"] = AGY_PROXY
        env["NO_PROXY"] = "localhost,127.0.0.1,172.20.0.1"
        agy_mode = "auto" if mode in ("plan", "review") else "accept-edits"
        cid = "" if new_session else str(info.get("agy_conversation_id") or "").strip()
        cmd = [
            AGY_BIN,
            "-p", clean_prompt or "Review uncommitted changes in this workspace.",
            "--mode", agy_mode,
            "--sandbox",
            "--add-dir", str(proj_dir),
            "--output-format", "json",
            "--print-timeout", f"{max(20, int(timeout_s) - 5)}s",
        ]
        if cid:
            cmd.extend(["--conversation", cid])
        rc, out, err, timed_out = self._run_subprocess(cmd, proj_dir, env, None, timeout_s, f"agy:{key}")
        new_cid, ans, err_msg = parse_agy_json(out)
        if new_cid:
            info["agy_conversation_id"] = new_cid
            st["active_project"] = key
            self._save_state(st)
        if timed_out:
            return {"ok": False, "error": f"agy 执行超时（>{timeout_s}s）", "project": key}
        if rc != 0 and not ans:
            return {"ok": False, "error": err_msg or err[-500:] or f"agy 退出码 {rc}", "project": key}

        g_status, g_diff = self._git_snapshot(proj_dir)
        return {
            "ok": True,
            "engine": "agy",
            "project": key,
            "path": str(proj_dir),
            "session_id": new_cid or cid,
            "reply": ans or "(已完成)",
            "git_status": g_status,
            "git_diff_stat": g_diff,
            "duration_ms": int((time.time() - t0) * 1000),
        }

    def git_op(self, action: str, project: str = "", message: str = "", branch: str = "", conv_key: str = "") -> dict[str, Any]:
        st = self._load_state()
        projs = st["projects"]
        key = (project or st.get("active_project") or "").strip()
        if not key or key not in projs:
            return {"ok": False, "error": f"未找到项目 `{key}`"}
        proj_dir = Path(str(projs[key].get("path") or ""))
        if not proj_dir.is_dir() or not is_safe_project_path(proj_dir, self.projects_root):
            return {"ok": False, "error": "项目目录不存在或不在白名单内"}

        act = (action or "status").strip().lower()
        if act == "status":
            gs, gd = self._git_snapshot(proj_dir)
            return {"ok": True, "project": key, "status": gs, "diff_stat": gd}
        if act == "diff":
            r = subprocess.run(["git", "diff", "--no-color"], cwd=str(proj_dir), capture_output=True, text=True, timeout=10)
            text = (r.stdout or "").strip()
            if not text:
                r2 = subprocess.run(["git", "status", "--short"], cwd=str(proj_dir), capture_output=True, text=True, timeout=10)
                text = (r2.stdout or "").strip() or "(暂无未提交改动)"
            return {"ok": True, "project": key, "diff": text[:4000], "truncated": len(text) > 4000}
        if act == "log":
            r = subprocess.run(["git", "log", "-n", "10", "--oneline"], cwd=str(proj_dir), capture_output=True, text=True, timeout=8)
            return {"ok": True, "project": key, "log": (r.stdout or "").strip()}
        if act == "commit":
            msg = (message or "chore: update via FMBot code_agent").strip()[:120]
            subprocess.run(["git", "add", "-A"], cwd=str(proj_dir), capture_output=True, text=True, timeout=10)
            r = subprocess.run(["git", "commit", "-m", msg], cwd=str(proj_dir), capture_output=True, text=True, timeout=10)
            return {"ok": r.returncode == 0, "project": key, "output": (r.stdout + r.stderr).strip()[:1000]}
        if act in ("push", "restart"):
            title = f"[{key}] git push {branch or 'origin HEAD'}" if act == "push" else f"[{key}] 重启服务 {branch or 'fmbot.service'}"
            appr = self.store.create_approval(
                kind="code_action",
                title=title,
                payload={"action": act, "project": key, "path": str(proj_dir), "branch": branch.strip()},
                conv_key=conv_key,
            )
            return {
                "ok": True,
                "pending_approval": True,
                "approval_id": appr["id"],
                "message": f"高危操作已加入审批队列（单号：{appr['id']}），请主人核对变动后回复 `/approve {appr['id']}` 放行执行。",
            }
        return {"ok": False, "error": f"不支持的 git_op: {act}"}

    def execute_approved_action(self, payload: dict[str, Any]) -> dict[str, Any]:
        act = str(payload.get("action") or "").strip().lower()
        proj_dir = Path(str(payload.get("path") or ""))
        if act == "push":
            if not proj_dir.is_dir() or not is_safe_project_path(proj_dir, self.projects_root):
                return {"ok": False, "error": "项目目录无效或不在白名单内"}
            checker = proj_dir / "ops" / "check_secrets.py"
            if checker.is_file():
                chk = subprocess.run(["python3", str(checker)], cwd=str(proj_dir), capture_output=True, text=True, timeout=20)
                if chk.returncode != 0:
                    return {"ok": False, "error": f"凭据扫描拦截了推送：{(chk.stdout + chk.stderr).strip()[:400]}"}
            env = os.environ.copy()
            env.setdefault("HTTPS_PROXY", CODEX_PROXY)
            branch = str(payload.get("branch") or "").strip()
            cmd = ["git", "push", "origin", branch] if branch else ["git", "push"]
            r = subprocess.run(cmd, cwd=str(proj_dir), capture_output=True, text=True, timeout=45, env=env)
            return {"ok": r.returncode == 0, "output": (r.stdout + "\n" + r.stderr).strip()[:1200]}
        if act == "restart":
            svc = str(payload.get("branch") or "fmbot.service").strip()
            if svc not in _RESTART_ALLOWLIST:
                return {"ok": False, "error": f"服务 `{svc}` 不在安全重启白名单内"}
            try:
                r = subprocess.run(["systemctl", "restart", svc], capture_output=True, text=True, timeout=20)
            except (OSError, subprocess.TimeoutExpired) as exc:
                return {"ok": False, "error": str(exc)}
            return {"ok": r.returncode == 0, "service": svc, "output": (r.stdout + r.stderr).strip()[:500]}
        return {"ok": False, "error": f"未知 code_action: {act}"}
