"""Muse-style SkillForge: Agent writes, tests in sandbox, and persists reusable tools."""
from __future__ import annotations

import json
import re
import time
from pathlib import Path

from .sandbox import _check_code_safety, run_python_sandbox


class SkillForge:
    def __init__(self, skills_dir: Path, workspace: Path):
        self.skills_dir = Path(skills_dir)
        self.workspace = Path(workspace)
        self.skills_dir.mkdir(parents=True, exist_ok=True)
        self.workspace.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def valid_name(name: str) -> bool:
        return bool(re.match(r"^[a-z][a-z0-9_]{2,40}$", name or ""))

    def list_skills(self) -> list[dict]:
        out: list[dict] = []
        for meta_fp in sorted(self.skills_dir.glob("*.json")):
            try:
                obj = json.loads(meta_fp.read_text(encoding="utf-8"))
                if isinstance(obj, dict) and obj.get("name"):
                    out.append(obj)
            except Exception:
                pass
        return out

    def get_skill(self, name: str) -> dict | None:
        meta_fp = self.skills_dir / f"{name}.json"
        code_fp = self.skills_dir / f"{name}.py"
        if not meta_fp.is_file() or not code_fp.is_file():
            return None
        obj = json.loads(meta_fp.read_text(encoding="utf-8"))
        obj["code"] = code_fp.read_text(encoding="utf-8")
        return obj

    def test_candidate(self, name: str, code: str, test_args: dict | None = None) -> dict:
        if not self.valid_name(name):
            return {"ok": False, "error": "Skill name must match ^[a-z][a-z0-9_]{2,40}$"}
        if "def run(" not in code:
            return {"ok": False, "error": "Skill Python code must define `def run(args: dict) -> str:`"}
        sec_err = _check_code_safety(code)
        if sec_err:
            return {"ok": False, "error": sec_err}
        res = run_python_sandbox(code, self.workspace, args=test_args or {}, timeout_s=15)
        if not res.get("ok"):
            return {"ok": False, "error": f"Sandbox smoke test failed: {res.get('stderr') or res.get('error')}", "sandbox": res}
        return {"ok": True, "stdout": res.get("stdout", "")}

    def save_skill(
        self,
        name: str,
        description: str,
        parameters_schema: dict,
        code: str,
        test_args: dict | None = None,
        author: str = "agent",
    ) -> dict:
        chk = self.test_candidate(name, code, test_args=test_args)
        if not chk.get("ok"):
            return chk
        schema = parameters_schema if isinstance(parameters_schema, dict) else {"type": "object", "properties": {}}
        if "type" not in schema:
            schema = {"type": "object", "properties": schema}
        code_fp = self.skills_dir / f"{name}.py"
        meta_fp = self.skills_dir / f"{name}.json"
        version = 1
        if code_fp.is_file():
            (self.skills_dir / f"{name}.bak.py").write_text(code_fp.read_text(encoding="utf-8", errors="ignore"), encoding="utf-8")
        if meta_fp.is_file():
            try:
                old_m = json.loads(meta_fp.read_text(encoding="utf-8"))
                version = int(old_m.get("version") or 1) + 1
            except Exception:
                version = 2
        meta = {
            "name": name,
            "version": version,
            "description": description.strip()[:300],
            "parameters": schema,
            "author": author,
            "created_at": time.time(),
            "last_smoke_output": str(chk.get("stdout") or "")[:300],
        }
        code_fp.write_text(code, encoding="utf-8")
        (self.skills_dir / f"{name}.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
        return {"ok": True, "skill": meta, "smoke_stdout": chk.get("stdout", "")}

    def execute_skill(self, name: str, args: dict | None = None) -> dict:
        sk = self.get_skill(name)
        if not sk:
            return {"ok": False, "error": f"Unknown custom skill: {name}"}
        return run_python_sandbox(sk["code"], self.workspace, args=args or {}, timeout_s=20)

    def delete_skill(self, name: str) -> bool:
        removed = False
        for ext in (".py", ".json"):
            fp = self.skills_dir / f"{name}{ext}"
            if fp.is_file():
                fp.unlink()
                removed = True
        return removed

    def record_reflection(self, lesson: str, category: str = "workflow", skill_name: str = "") -> dict:
        clean = " ".join((lesson or "").split()).strip()[:500]
        if not clean:
            return {"ok": False, "error": "lesson cannot be empty"}
        entry = {
            "id": f"ref_{int(time.time() * 1000)}",
            "category": (category or "workflow").strip()[:32],
            "skill_name": (skill_name or "").strip()[:48],
            "lesson": clean,
            "created_at": time.time(),
        }
        rf = self.workspace / "self_improvements.jsonl"
        with rf.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
        return {"ok": True, "entry": entry}

    def recent_reflections(self, limit: int = 8) -> list[dict]:
        rf = self.workspace / "self_improvements.jsonl"
        if not rf.is_file():
            return []
        out: list[dict] = []
        for ln in rf.read_text(encoding="utf-8", errors="ignore").splitlines():
            ln = ln.strip()
            if not ln:
                continue
            try:
                obj = json.loads(ln)
                if isinstance(obj, dict) and obj.get("lesson"):
                    out.append(obj)
            except Exception:
                pass
        return out[-max(1, int(limit)):]
