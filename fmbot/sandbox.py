"""Isolated sandbox runner for Python, Shell, and headless browser inspection."""
from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
from pathlib import Path

FORBIDDEN_PATH_TOKENS = (
    "/opt/fm-cosmobot/runtime",
    "/opt/fmbot/legacy-runtime",
    "/opt/fm-agy-accounts",
    "/opt/fmbot/runtime",
    "/etc/shadow",
    "/etc/passwd",
    "tavily-keys.json",
    "config.toml",
    ".ssh/",
)


def _clean_env(workspace: Path) -> dict[str, str]:
    # Strip every secret/token/cookie from sandbox environment
    safe = {
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "PYTHONIOENCODING": "utf-8",
        "HOME": str(workspace),
        "FMBOT_WORKSPACE": str(workspace),
    }
    return safe


def _check_code_safety(text: str) -> str | None:
    low = (text or "").lower()
    for tok in FORBIDDEN_PATH_TOKENS:
        if tok.lower() in low:
            return f"Blocked access to protected path token: {tok}"
    return None


def run_python_sandbox(code: str, workspace: Path, args: dict | None = None, timeout_s: int = 15) -> dict:
    err = _check_code_safety(code)
    if err:
        return {"ok": False, "error": err}
    workspace.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=str(workspace), prefix="py_") as td:
        script_fp = Path(td) / "task.py"
        args_json = json.dumps(args or {}, ensure_ascii=False)
        wrapped = (
            "import json, os\n"
            f"ARGS = json.loads({args_json!r})\n"
            + code
            + "\nif 'run' in globals() and callable(globals()['run']) and '__FMBOT_SKIP_AUTO__' not in globals():\n"
            "    _res = run(ARGS)\n"
            "    if _res is not None:\n"
            "        print(_res if isinstance(_res, str) else json.dumps(_res, ensure_ascii=False, default=str))\n"
        )
        script_fp.write_text(wrapped, encoding="utf-8")
        try:
            proc = subprocess.run(
                ["python3", str(script_fp)],
                cwd=str(workspace),
                env=_clean_env(workspace),
                capture_output=True,
                text=True,
                timeout=max(2, min(45, int(timeout_s))),
            )
            out = (proc.stdout or "").strip()
            err_s = (proc.stderr or "").strip()
            return {
                "ok": proc.returncode == 0,
                "returncode": proc.returncode,
                "stdout": out[:6000],
                "stderr": err_s[:2000],
            }
        except subprocess.TimeoutExpired:
            return {"ok": False, "error": f"Python sandbox timed out after {timeout_s}s"}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}


def run_shell_sandbox(command: str, workspace: Path, timeout_s: int = 15) -> dict:
    err = _check_code_safety(command)
    if err:
        return {"ok": False, "error": err}
    if re.search(r"\b(rm\s+-rf\s+/|shutdown|reboot|mkfs|dd\s+if=)\b", command):
        return {"ok": False, "error": "Blocked destructive system command"}
    workspace.mkdir(parents=True, exist_ok=True)
    try:
        proc = subprocess.run(
            ["bash", "-lc", command],
            cwd=str(workspace),
            env=_clean_env(workspace),
            capture_output=True,
            text=True,
            timeout=max(2, min(45, int(timeout_s))),
        )
        return {
            "ok": proc.returncode == 0,
            "returncode": proc.returncode,
            "stdout": (proc.stdout or "").strip()[:6000],
            "stderr": (proc.stderr or "").strip()[:2000],
        }
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": f"Shell command timed out after {timeout_s}s"}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def browse_url_sandbox(url: str, workspace: Path, timeout_s: int = 25) -> dict:
    u = (url or "").strip()
    if not re.match(r"^https?://", u, re.IGNORECASE):
        return {"ok": False, "error": "Only http:// or https:// URLs are allowed"}
    if re.search(r"127\.0\.0\.1|localhost|172\.20\.", u):
        return {"ok": False, "error": "Internal service URLs are blocked in browser sandbox"}
    # Try Playwright Chromium if available on host, else clean HTTP fetch
    pw_node = Path("/opt/fm-shadcn-ui/node_modules/playwright/index.mjs")
    if pw_node.is_file() and Path("/root/.cache/ms-playwright").is_dir():
        js = f'''
import {{ chromium }} from {str(pw_node)!r};
import fs from 'fs';
const exec = fs.readdirSync('/root/.cache/ms-playwright')
  .filter(d => d.startsWith('chromium-'))
  .map(d => '/root/.cache/ms-playwright/' + d + '/chrome-linux64/chrome')
  .find(p => fs.existsSync(p));
if (!exec) throw new Error('chrome binary not found');
const browser = await chromium.launch({{ headless: true, executablePath: exec }});
const page = await browser.newPage();
await page.goto({u!r}, {{ waitUntil: 'domcontentloaded', timeout: {int(timeout_s) * 1000} }});
await page.waitForTimeout(1200);
const title = await page.title();
const text = await page.evaluate(() => (document.body?.innerText || '').slice(0, 5000));
await browser.close();
console.log(JSON.stringify({{ ok: true, title, text }}));
'''
        with tempfile.NamedTemporaryFile("w", suffix=".mjs", dir=str(workspace), delete=True, encoding="utf-8") as tf:
            tf.write(js)
            tf.flush()
            try:
                proc = subprocess.run(
                    ["node", tf.name],
                    cwd=str(workspace),
                    capture_output=True,
                    text=True,
                    timeout=timeout_s + 8,
                )
                if proc.returncode == 0 and proc.stdout.strip():
                    return json.loads(proc.stdout.strip().splitlines()[-1])
            except Exception:
                pass
    # Fallback plain HTTP extract
    try:
        from urllib.request import Request, urlopen
        req = Request(u, headers={"User-Agent": "Mozilla/5.0 FMBot/0.1"})
        html = urlopen(req, timeout=12.0).read().decode("utf-8", errors="ignore")
        title_m = re.search(r"<title[^>]*>([\s\S]*?)</title>", html, re.IGNORECASE)
        clean = re.sub(r"<(script|style)[^>]*>[\s\S]*?</\1>", " ", html, flags=re.IGNORECASE)
        clean = re.sub(r"<[^>]+>", " ", clean)
        clean = re.sub(r"\s+", " ", clean).strip()
        return {"ok": True, "title": (title_m.group(1).strip() if title_m else ""), "text": clean[:5000], "via": "http"}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
