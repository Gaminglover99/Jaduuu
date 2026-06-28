"""Server endpoints — upi.max_live_qr + telegram.worker_chat_ids round-trip.

Chạy:
    .venv/bin/python test/check_upi_live_qr_endpoints.py

Kiểm Pydantic field (max_live_qr, worker_chat_ids list cap 20), server serialize
coverage (max_live_qr ≥4 site), telegram GET trả worker_chat_ids, set_credentials
call-site truyền list, distinct-guard list-aware server-side.
"""
from __future__ import annotations

import sys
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


def _expect_raise(fn, exc_types=(Exception,)):
    try:
        fn()
    except exc_types:
        return
    raise AssertionError("expected raise, none raised")


def t01_pydantic_max_live_qr():
    from pydantic import ValidationError
    from gpt_signup_hybrid.web.server import SetUpiConfigRequest
    assert SetUpiConfigRequest(max_live_qr=0).max_live_qr == 0
    assert SetUpiConfigRequest(max_live_qr=50).max_live_qr == 50
    _expect_raise(lambda: SetUpiConfigRequest(max_live_qr=51),
                  exc_types=(ValidationError,))


def t02_pydantic_worker_chat_ids():
    from pydantic import ValidationError
    from gpt_signup_hybrid.web.server import SetTelegramConfigRequest
    r = SetTelegramConfigRequest(worker_chat_ids=["-1", "-2"])
    assert r.worker_chat_ids == ["-1", "-2"]
    assert SetTelegramConfigRequest().worker_chat_ids is None
    # cap 20
    _expect_raise(lambda: SetTelegramConfigRequest(worker_chat_ids=["-1"] * 21),
                  exc_types=(ValidationError,))


def t03_server_max_live_qr_coverage():
    src = (ROOT / "web" / "server.py").read_text(encoding="utf-8")
    n = src.count('"max_live_qr": um.max_live_qr')
    assert n >= 4, f"chỉ {n} site (cần >=4)"


def t04_get_telegram_returns_worker_list():
    src = (ROOT / "web" / "server.py").read_text(encoding="utf-8")
    assert '"worker_chat_ids": n.worker_chat_ids' in src


def t05_set_credentials_passes_list():
    src = (ROOT / "web" / "server.py").read_text(encoding="utf-8")
    assert "n.set_credentials(bot_token, worker_chat_ids" in src


def t06_distinct_guard_list_aware():
    src = (ROOT / "web" / "server.py").read_text(encoding="utf-8")
    # check admin ∈ worker list → 400 (list-aware, không chỉ scalar chat_id)
    assert "admin_chat_id in worker_chat_ids" in src


def main() -> int:
    tests = [
        ("01 Pydantic max_live_qr ge=0 le=50", t01_pydantic_max_live_qr),
        ("02 Pydantic worker_chat_ids list cap20", t02_pydantic_worker_chat_ids),
        ("03 server max_live_qr ≥4 serialize site", t03_server_max_live_qr_coverage),
        ("04 GET telegram returns worker_chat_ids", t04_get_telegram_returns_worker_list),
        ("05 set_credentials passes list", t05_set_credentials_passes_list),
        ("06 distinct-guard list-aware (400)", t06_distinct_guard_list_aware),
    ]
    for label, fn in tests:
        _check(label, fn)
    print(f"\n--- summary: {PASSED} pass, {FAILED} fail ---", flush=True)
    return 0 if FAILED == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
