"""Build the two submission archives (design doc 1.2, 16.2).

Usage: python scripts/package.py --name YourName --uid 123456789 [--out-dir ../dist]
1. Regenerates FourEyes/agents/*.md from src/prompts/.
2. {name}-FourEyes-{uid}-requirements.tar.gz  -> FourEyes/
3. {name}-FourEyes-{uid}-whole.tar.gz         -> FourEyes/, src/, tests/ (no raw data, runs, venvs, caches, keys)
"""
from __future__ import annotations

import argparse
import subprocess
import sys
import tarfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
EXCLUDE_DIRS = {"raw", "runs", "sample", "__pycache__", ".pytest_cache", ".venv", "venv", "node_modules",
                ".mypy_cache", "foureyes.egg-info"}
EXCLUDE_SUFFIXES = {".parquet", ".pyc", ".env"}
ALLOWED_ENV = {"canary.env"}


def keep(path: Path) -> bool:
    rel = path.relative_to(ROOT)
    if any(part in EXCLUDE_DIRS for part in rel.parts):
        return False
    if rel.parts[:3] == ("src", "data", "raw") or rel.parts[:2] == ("src", "runs"):
        return False
    if path.suffix in EXCLUDE_SUFFIXES and path.name not in ALLOWED_ENV:
        return False
    return path.name not in (".DS_Store", ".env")


def add_tree(tar: tarfile.TarFile, top: str) -> int:
    n = 0
    for path in sorted((ROOT / top).rglob("*")):
        if path.is_file() and keep(path):
            tar.add(path, arcname=str(path.relative_to(ROOT)))
            n += 1
    return n


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--name", required=True)
    ap.add_argument("--uid", required=True)
    ap.add_argument("--out-dir", type=Path, default=ROOT / "dist")
    args = ap.parse_args()
    subprocess.run([sys.executable, str(ROOT / "src" / "scripts" / "gen_agent_docs.py")], check=True)
    args.out_dir.mkdir(parents=True, exist_ok=True)
    req = args.out_dir / f"{args.name}-FourEyes-{args.uid}-requirements.tar.gz"
    whole = args.out_dir / f"{args.name}-FourEyes-{args.uid}-whole.tar.gz"
    with tarfile.open(req, "w:gz") as tar:
        n = add_tree(tar, "FourEyes")
    print(f"{req} ({n} files)")
    with tarfile.open(whole, "w:gz") as tar:
        n = sum(add_tree(tar, top) for top in ("FourEyes", "src", "tests"))
    print(f"{whole} ({n} files)")


if __name__ == "__main__":
    main()
