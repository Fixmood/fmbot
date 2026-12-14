#!/usr/bin/env python3
import datetime
import os
import shutil
import sqlite3
import subprocess
from pathlib import Path

root = Path("/opt/fm-backups")
stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
target = root / stamp
root.mkdir(parents=True, exist_ok=True)
os.chmod(root, 0o700)
target.mkdir(parents=True, exist_ok=False)
os.chmod(target, 0o700)


def sqlite_backup(source: Path, name: str) -> None:
    destination = target / name
    source_db = sqlite3.connect(f"file:{source}?mode=ro", uri=True)
    destination_db = sqlite3.connect(destination)
    try:
        source_db.backup(destination_db)
        result = destination_db.execute("pragma integrity_check").fetchone()[0]
        if result != "ok":
            raise RuntimeError(f"integrity_check failed for {source}: {result}")
    finally:
        destination_db.close()
        source_db.close()
    subprocess.run(["zstd", "-q", "-T0", "-3", "--rm", str(destination)], check=True)


sqlite_backup(Path("/opt/fmbot/legacy-runtime/cosmobot.sqlite3"), "cosmobot.sqlite3")
sqlite_backup(Path("/opt/fm-domain/data/fm-domain.sqlite3"), "fm-domain.sqlite3")
sqlite_backup(Path("/opt/fmbot/data/fmbot.db"), "fmbot.sqlite3")
shutil.copy2("/opt/fmbot/legacy-runtime/config.toml", target / "config.toml")

for directory in ("memory", "skills"):
    source = Path("/opt/fmbot/legacy-runtime") / directory
    if source.exists():
        subprocess.run(
            ["tar", "--zstd", "-cf", str(target / f"{directory}.tar.zst"), "-C", str(source.parent), directory],
            check=True,
        )

(target / "COMPLETE").write_text(datetime.datetime.now().isoformat() + "\n", encoding="ascii")

cutoff = datetime.datetime.now() - datetime.timedelta(days=7)
for candidate in root.iterdir():
    if candidate == target or not candidate.is_dir():
        continue
    try:
        modified = datetime.datetime.fromtimestamp(candidate.stat().st_mtime)
    except OSError:
        continue
    if modified < cutoff:
        shutil.rmtree(candidate)

print(target)
