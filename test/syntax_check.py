"""Parse AST cho toàn bộ Python source trong repo."""
from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SKIP_DIRS = {".git", ".venv", "node_modules"}


def main() -> int:
    checked = 0
    for path in ROOT.rglob("*.py"):
        if any(part in SKIP_DIRS for part in path.parts):
            continue
        ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        checked += 1
    print(f"[PASS] parsed {checked} Python files", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
