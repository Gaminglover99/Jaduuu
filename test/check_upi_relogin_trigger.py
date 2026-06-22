"""Unit test truth table cho `_should_retry_cycle` (outer-loop retry trigger).

Chạy:
    .venv/bin/python test/check_upi_relogin_trigger.py

Trigger: retry ⟺ cycle có >=1 approve attempt VÀ tất cả là IP/edge/proxy reject
(result=="blocked" HOẶC http 403/429 HOẶC transport error SSL/proxy/connection).
KHÔNG retry khi approved/backend-exception(http=200)/code-bug/http-khác.
Pure function, không network.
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


def _blocked(cycle: int) -> dict:
    return {"result": "blocked", "http_status": 200, "cycle": cycle}


def _http(code: int, cycle: int) -> dict:
    return {"result": None, "http_status": code, "cycle": cycle}


def _exc(error_type: str, cycle: int) -> dict:
    # curl ném exception trong approve loop → http_status=None + error_type.
    return {"result": None, "http_status": None, "error_type": error_type, "cycle": cycle}


def t01_all_blocked_true():
    from gpt_signup_hybrid.web.upi_runner import _should_retry_cycle
    assert _should_retry_cycle([_blocked(1) for _ in range(5)], 1) is True


def t02_empty_false():
    from gpt_signup_hybrid.web.upi_runner import _should_retry_cycle
    assert _should_retry_cycle([], 1) is False


def t03_one_approved_false():
    from gpt_signup_hybrid.web.upi_runner import _should_retry_cycle
    attempts = [_blocked(1) for _ in range(4)] + [
        {"result": "approved", "http_status": 200, "cycle": 1}]
    assert _should_retry_cycle(attempts, 1) is False


def t04_all_ssl_error_true():
    # http=None + SSLError/ConnError (proxy/SID chết) → SẼ retry (rotate IP).
    from gpt_signup_hybrid.web.upi_runner import _should_retry_cycle
    attempts = [_exc("SSLError", 1), _exc("ConnError", 1), _exc("ProxyError", 1)]
    assert _should_retry_cycle(attempts, 1) is True


def t05_mixed_cycle_only_this():
    from gpt_signup_hybrid.web.upi_runner import _should_retry_cycle
    attempts = [_blocked(1) for _ in range(5)] + [_blocked(2) for _ in range(5)]
    assert _should_retry_cycle(attempts, 2) is True


def t06_other_cycle_empty_false():
    from gpt_signup_hybrid.web.upi_runner import _should_retry_cycle
    assert _should_retry_cycle([_blocked(1) for _ in range(5)], 2) is False


def t07_blocked_plus_403_true():
    # Case thực tế: 6 blocked + 3 http=403 (IP edge block) → SẼ retry.
    from gpt_signup_hybrid.web.upi_runner import _should_retry_cycle
    attempts = [_blocked(1) for _ in range(6)] + [_http(403, 1) for _ in range(3)]
    assert _should_retry_cycle(attempts, 1) is True


def t08_all_403_true():
    from gpt_signup_hybrid.web.upi_runner import _should_retry_cycle
    assert _should_retry_cycle([_http(403, 1), _http(429, 1)], 1) is True


def t09_blocked_plus_500_false():
    # http=500 (server error) KHÔNG phải IP-block → không retry.
    from gpt_signup_hybrid.web.upi_runner import _should_retry_cycle
    attempts = [_blocked(1), _http(500, 1)]
    assert _should_retry_cycle(attempts, 1) is False


def t10_backend_exception_false():
    # result=="exception" http=200 (backend hiccup) → không retry.
    from gpt_signup_hybrid.web.upi_runner import _should_retry_cycle
    attempts = [_blocked(1), {"result": "exception", "http_status": 200, "cycle": 1}]
    assert _should_retry_cycle(attempts, 1) is False


def t11_code_bug_exception_false():
    # http=None nhưng error_type là code-bug (KeyError) → KHÔNG retry (không phải IP).
    from gpt_signup_hybrid.web.upi_runner import _should_retry_cycle
    attempts = [_blocked(1), _exc("KeyError", 1)]
    assert _should_retry_cycle(attempts, 1) is False


def t12_blocked_plus_ssl_true():
    # Mix blocked + SSLError → vẫn toàn IP/proxy reject → SẼ retry.
    from gpt_signup_hybrid.web.upi_runner import _should_retry_cycle
    attempts = [_blocked(1) for _ in range(4)] + [_exc("SSLError", 1)]
    assert _should_retry_cycle(attempts, 1) is True


def main() -> int:
    tests = [
        ("01 5/5 blocked → True", t01_all_blocked_true),
        ("02 empty → False", t02_empty_false),
        ("03 có 1 approved → False", t03_one_approved_false),
        ("04 toàn SSL/proxy error → True (rotate IP)", t04_all_ssl_error_true),
        ("05 mixed cycle, xét cycle=2 → True", t05_mixed_cycle_only_this),
        ("06 cycle khác → empty → False", t06_other_cycle_empty_false),
        ("07 6 blocked + 3 http403 → True (case thực)", t07_blocked_plus_403_true),
        ("08 toàn 403/429 → True", t08_all_403_true),
        ("09 blocked + http500 → False", t09_blocked_plus_500_false),
        ("10 blocked + backend exception → False", t10_backend_exception_false),
        ("11 blocked + code-bug exception → False", t11_code_bug_exception_false),
        ("12 blocked + SSLError → True", t12_blocked_plus_ssl_true),
    ]
    for label, fn in tests:
        _check(label, fn)
    print(f"\n--- summary: {PASSED} pass, {FAILED} fail ---", flush=True)
    return 0 if FAILED == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
