"""Settings plumbing cho upi.max_live_qr + telegram.worker_chat_ids.

Chạy:
    .venv/bin/python test/check_upi_live_qr_config.py

Kiểm manager (default/setter/apply_settings), Pydantic field, DB layer
(allowlist + type-validator round-trip cho cả 2 key), distinct-guard list-aware
(admin group phải khác mọi worker group, kể cả ghi 1 key đơn lẻ).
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


def _fresh_repo():
    from gpt_signup_hybrid.db.engine import DatabaseEngine
    from gpt_signup_hybrid.db import get_settings_repo
    p = os.path.join(tempfile.mkdtemp(), "t.db")
    return get_settings_repo(DatabaseEngine(db_path=p))


def t01_manager_default():
    from gpt_signup_hybrid.web.manager import (
        UpiJobManager, _DEFAULT_UPI_MAX_LIVE_QR,
    )
    assert _DEFAULT_UPI_MAX_LIVE_QR == 0
    assert UpiJobManager().max_live_qr == 0


def t02_manager_setter_bounds():
    from gpt_signup_hybrid.web.manager import UpiJobManager
    um = UpiJobManager()
    um.set_max_live_qr(50)
    assert um.max_live_qr == 50
    um.set_max_live_qr(0)  # 0 = tắt, hợp lệ
    assert um.max_live_qr == 0
    _expect_raise(lambda: um.set_max_live_qr(-1))
    _expect_raise(lambda: um.set_max_live_qr(51))


def t03_manager_apply_settings():
    from gpt_signup_hybrid.web.manager import UpiJobManager
    um = UpiJobManager()
    um.apply_settings({"upi.max_live_qr": 5})
    assert um.max_live_qr == 5
    # out-of-range → giữ giá trị cũ.
    um.apply_settings({"upi.max_live_qr": 99})
    assert um.max_live_qr == 5


def t04_pydantic_field():
    from pydantic import ValidationError
    from gpt_signup_hybrid.web.server import SetUpiConfigRequest
    assert SetUpiConfigRequest(max_live_qr=0).max_live_qr == 0
    assert SetUpiConfigRequest(max_live_qr=50).max_live_qr == 50
    _expect_raise(lambda: SetUpiConfigRequest(max_live_qr=51),
                  exc_types=(ValidationError,))


def t05_db_max_live_qr():
    from gpt_signup_hybrid.db.repositories import _EXACT_KEYS
    assert "upi.max_live_qr" in _EXACT_KEYS
    repo = _fresh_repo()
    repo.bulk_set({"upi.max_live_qr": 5})
    assert repo.get("upi.max_live_qr") == 5
    repo.bulk_set({"upi.max_live_qr": 0})
    assert repo.get("upi.max_live_qr") == 0
    for bad in (51, -1, "x", True):
        _expect_raise(lambda b=bad: repo.bulk_set({"upi.max_live_qr": b}),
                      exc_types=(Exception,))


def t06_db_worker_chat_ids():
    from gpt_signup_hybrid.db.repositories import _EXACT_KEYS
    assert "telegram.worker_chat_ids" in _EXACT_KEYS
    repo = _fresh_repo()
    repo.bulk_set({"telegram.worker_chat_ids": ["-100111", "-100222"]})
    assert repo.get("telegram.worker_chat_ids") == ["-100111", "-100222"]
    repo.bulk_set({"telegram.worker_chat_ids": None})
    assert repo.get("telegram.worker_chat_ids") is None
    for bad in ("x", [123], ["x" * 65], ["x"] * 21):
        _expect_raise(lambda b=bad: repo.bulk_set({"telegram.worker_chat_ids": b}),
                      exc_types=(Exception,))


def t07_separation_list_aware():
    repo = _fresh_repo()
    # admin trùng 1 phần tử worker list → raise
    _expect_raise(
        lambda: repo.bulk_set({
            "telegram.worker_chat_ids": ["-100111", "-100222"],
            "telegram.admin_chat_id": "-100111",
        }),
        exc_types=(Exception,),
    )
    # distinct OK
    repo.bulk_set({
        "telegram.worker_chat_ids": ["-100111", "-100222"],
        "telegram.admin_chat_id": "-100999",
    })
    assert repo.get("telegram.admin_chat_id") == "-100999"
    # legacy: admin trùng telegram.chat_id vẫn raise
    repo2 = _fresh_repo()
    _expect_raise(
        lambda: repo2.bulk_set({
            "telegram.chat_id": "-100111",
            "telegram.admin_chat_id": "-100111",
        }),
        exc_types=(Exception,),
    )


def t08_separation_admin_alone_vs_db_worker():
    # Ghi admin_chat_id ĐƠN LẺ trùng 1 phần tử worker_chat_ids đã có trong DB
    # → phải raise (combo plaintext không lọt vào worker group).
    repo = _fresh_repo()
    repo.bulk_set({"telegram.worker_chat_ids": ["-100111", "-100222"]})
    _expect_raise(
        lambda: repo.bulk_set({"telegram.admin_chat_id": "-100222"}),
        exc_types=(Exception,),
    )
    # admin distinct với mọi worker → OK
    repo.bulk_set({"telegram.admin_chat_id": "-100888"})
    assert repo.get("telegram.admin_chat_id") == "-100888"


def main() -> int:
    tests = [
        ("01 manager default max_live_qr = 0", t01_manager_default),
        ("02 setter bounds [0,50]", t02_manager_setter_bounds),
        ("03 apply_settings + range guard", t03_manager_apply_settings),
        ("04 Pydantic field ge=0 le=50", t04_pydantic_field),
        ("05 DB max_live_qr allowlist + validator", t05_db_max_live_qr),
        ("06 DB worker_chat_ids list validator", t06_db_worker_chat_ids),
        ("07 separation list-aware (worker+admin)", t07_separation_list_aware),
        ("08 separation admin-alone vs DB worker", t08_separation_admin_alone_vs_db_worker),
    ]
    for label, fn in tests:
        _check(label, fn)
    print(f"\n--- summary: {PASSED} pass, {FAILED} fail ---", flush=True)
    return 0 if FAILED == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
