"""Phase 3 — settings plumbing cho upi.max_outer_cycles.

Chạy:
    .venv/bin/python test/check_upi_max_cycles_config.py

Kiểm manager (default/setter/apply_settings), Pydantic field, DB layer (allowlist
+ type-validator round-trip — RT C1), server coverage 4 site (RT C12).
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT.parent))

PASSED = 0
FAILED = 0


def _check(label: str, fn) -> None:
    global PASSED, FAILED
    try:
        fn()
        print(f"[PASS] {label}", flush=True)
        PASSED += 1
    except Exception as exc:  # noqa: BLE001
        print(f"[FAIL] {label} :: {type(exc).__name__}: {exc}", flush=True)
        FAILED += 1


def _expect_raise(fn, exc_types=(ValueError,)):
    try:
        fn()
    except exc_types:
        return
    raise AssertionError("expected raise, none raised")


def t01_manager_default():
    from gpt_signup_hybrid.web.manager import (
        UpiJobManager, _DEFAULT_UPI_MAX_OUTER_CYCLES,
    )
    assert _DEFAULT_UPI_MAX_OUTER_CYCLES == 2
    assert UpiJobManager().max_outer_cycles == 2


def t02_manager_setter_bounds():
    from gpt_signup_hybrid.web.manager import UpiJobManager
    um = UpiJobManager()
    um.set_max_outer_cycles(5)
    assert um.max_outer_cycles == 5
    _expect_raise(lambda: um.set_max_outer_cycles(0))
    _expect_raise(lambda: um.set_max_outer_cycles(6))


def t03_manager_apply_settings():
    from gpt_signup_hybrid.web.manager import UpiJobManager
    um = UpiJobManager()
    um.apply_settings({"upi.max_outer_cycles": 3})
    assert um.max_outer_cycles == 3
    # out-of-range → giữ giá trị cũ.
    um.apply_settings({"upi.max_outer_cycles": 9})
    assert um.max_outer_cycles == 3


def t04_pydantic_field():
    from pydantic import ValidationError
    from gpt_signup_hybrid.web.server import SetUpiConfigRequest
    assert SetUpiConfigRequest(max_outer_cycles=4).max_outer_cycles == 4
    _expect_raise(lambda: SetUpiConfigRequest(max_outer_cycles=9),
                  exc_types=(ValidationError,))


def t05_db_allowlist_and_validator():
    # RT C1 — thiếu allowlist → bulk_set raise "key not in whitelist"; thiếu
    # type-validator → out-of-range persist silently. Round-trip thật.
    from gpt_signup_hybrid.db.engine import DatabaseEngine
    from gpt_signup_hybrid.db import get_settings_repo
    from gpt_signup_hybrid.db.repositories import _EXACT_KEYS
    assert "upi.max_outer_cycles" in _EXACT_KEYS
    p = os.path.join(tempfile.mkdtemp(), "t.db")
    repo = get_settings_repo(DatabaseEngine(db_path=p))
    repo.bulk_set({"upi.max_outer_cycles": 3})
    assert repo.get("upi.max_outer_cycles") == 3
    for bad in (9, 0, "x", True):
        _expect_raise(lambda b=bad: repo.bulk_set({"upi.max_outer_cycles": b}),
                      exc_types=(Exception,))


def t06_server_coverage_4_sites():
    # RT C12 — 4 serialize site (snapshot + GET jobs + GET config + POST resp).
    src = (ROOT / "web" / "server.py").read_text(encoding="utf-8")
    n = src.count('"max_outer_cycles": um.max_outer_cycles')
    assert n >= 4, f"chỉ {n} site (cần >=4)"


def main() -> int:
    tests = [
        ("01 manager default = 2", t01_manager_default),
        ("02 setter bounds [1,5]", t02_manager_setter_bounds),
        ("03 apply_settings + range guard", t03_manager_apply_settings),
        ("04 Pydantic field ge=1 le=5", t04_pydantic_field),
        ("05 DB allowlist + type-validator (RT C1)", t05_db_allowlist_and_validator),
        ("06 server 4 serialize site (RT C12)", t06_server_coverage_4_sites),
    ]
    for label, fn in tests:
        _check(label, fn)
    print(f"\n--- summary: {PASSED} pass, {FAILED} fail ---", flush=True)
    return 0 if FAILED == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
