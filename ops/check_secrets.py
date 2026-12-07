"""Static credential scanner for tracked FMBot source files."""
from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PATTERNS = [
    (re.compile(r"sk-[A-Za-z0-9]{20,}"), "OpenAI/DeepSeek API key"),
    (re.compile(r"tvly-[A-Za-z0-9_-]{16,}"), "Tavily API key"),
    (re.compile(r"ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}"), "GitHub token"),
    (re.compile(r"-----BEGIN (?:OPENSSH |RSA |EC )?PRIVATE KEY-----"), "Private key"),
]


def iter_files() -> list[Path]:
    res = subprocess.run(["git", "ls-files"], cwd=ROOT, capture_output=True, text=True)
    if res.returncode == 0 and res.stdout.strip():
        return [ROOT / ln for ln in res.stdout.splitlines() if ln.strip()]
    return [p for p in ROOT.rglob("*") if p.is_file() and ".venv" not in p.parts and "data" not in p.parts and "__pycache__" not in p.parts and ".git" not in p.parts]


def main() -> int:
    hits: list[str] = []
    for fp in iter_files():
        if fp.suffix in (".png", ".jpg", ".jpeg", ".webp", ".db") or fp.name == "check_secrets.py":
            continue
        try:
            txt = fp.read_text(encoding="utf-8", errors="ignore")
        except Exception:
            continue
        for pat, label in PATTERNS:
            for m in pat.finditer(txt):
                hits.append(f"{fp.relative_to(ROOT)}: {label} ({m.group(0)[:8]}...)")
    if hits:
        print("SECRET_SCAN_FAILED:")
        for h in hits:
            print(" ", h)
        return 1
    print("FMBOT_SECRET_SCAN_PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
