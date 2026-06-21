"""Structure guards cho outer-loop refactor (Phase 2).

Chạy:
    .venv/bin/python test/check_upi_outer_loop_structure.py

Kiểm: signature mới, cycle_count serialize, clamp/cooldown/mask/proxy_used
hiện diện trong source. Deterministic, không network.
"""
from __future__ import annotations

import ast
import inspect
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT.parent))

RUNNER_SRC = (ROOT / "web" / "upi_runner.py").read_text(encoding="utf-8")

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


def t01_cycle_count_default():
    from gpt_signup_hybrid.web.upi_runner import UpiQrResult
    assert UpiQrResult(ok=False, email="x").cycle_count == 1


def t02_cycle_count_serialized():
    from gpt_signup_hybrid.web.upi_runner import UpiQrResult
    assert "cycle_count" in UpiQrResult(ok=False, email="x").to_dict()


def t03_signature_new_params():
    from gpt_signup_hybrid.web.upi_runner import run_upi_qr_probe
    sig = inspect.signature(run_upi_qr_probe)
    assert "max_outer_cycles" in sig.parameters
    assert sig.parameters["max_outer_cycles"].default == 1
    assert "acquire_login_proxy" in sig.parameters
    assert sig.parameters["acquire_login_proxy"].default is None
    assert "job_timeout" in sig.parameters


def t04_run_one_cycle_exists():
    from gpt_signup_hybrid.web.upi_runner import _run_one_cycle, _CycleResult  # noqa: F401
    assert inspect.iscoroutinefunction(_run_one_cycle)


def t05_source_guards():
    for token in (
        "_should_retry_cycle(",
        "cycle_count=cycle_used",
        "_register_proxy_mask",
        "INTER_CYCLE_COOLDOWN",
        "max(1, min(5",
    ):
        assert token in RUNNER_SRC, f"thiếu token: {token!r}"


def t06_summarize_keeps_cycle():
    from gpt_signup_hybrid.web.upi_runner import _summarize_approve
    out = _summarize_approve([{"result": "blocked", "cycle": 2}])
    assert out and "cycle" in out[0] and out[0]["cycle"] == 2


def t07_proxy_used_is_current():
    # RT C3 — proxy_used phải = current_login_proxy (proxy cycle cuối), KHÔNG
    # còn proxy_used=login_proxy (sẽ gán token cycle-2 với IP cycle-1).
    assert "proxy_used=current_login_proxy" in RUNNER_SRC
    assert "proxy_used=login_proxy" not in RUNNER_SRC


def t08_ast_parse_clean():
    ast.parse(RUNNER_SRC)


def main() -> int:
    tests = [
        ("01 UpiQrResult.cycle_count default 1", t01_cycle_count_default),
        ("02 cycle_count trong to_dict()", t02_cycle_count_serialized),
        ("03 signature max_outer_cycles/acquire/job_timeout", t03_signature_new_params),
        ("04 _run_one_cycle coroutine + _CycleResult", t04_run_one_cycle_exists),
        ("05 source guards (helper/clamp/cooldown/mask)", t05_source_guards),
        ("06 _summarize_approve giữ tag cycle (RT C15)", t06_summarize_keeps_cycle),
        ("07 proxy_used=current_login_proxy (RT C3)", t07_proxy_used_is_current),
        ("08 ast.parse sạch", t08_ast_parse_clean),
    ]
    for label, fn in tests:
        _check(label, fn)
    print(f"\n--- summary: {PASSED} pass, {FAILED} fail ---", flush=True)
    return 0 if FAILED == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
