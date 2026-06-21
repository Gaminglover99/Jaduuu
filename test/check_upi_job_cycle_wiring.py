"""Phase 4 — manager wiring outer-loop cho UpiJob.

Chạy:
    .venv/bin/python test/check_upi_job_cycle_wiring.py

Kiểm UpiJob.cycle_count serialize (RT C13) + _run_job source-asserts: pass
max_outer_cycles + callback (gated login_via_proxy) + job_timeout scaled +
job.cycle_count map + job._active_proxy sync (RT C3).
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT.parent))

MGR_SRC = (ROOT / "web" / "manager.py").read_text(encoding="utf-8")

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


def t01_job_cycle_count_default():
    from gpt_signup_hybrid.web.manager import UpiJob
    assert UpiJob(id="x", email="e@e", password="p").cycle_count == 1


def t02_job_cycle_count_serialized():
    # RT C13 — to_dict() là dict literal thủ công, field KHÔNG tự serialize.
    from gpt_signup_hybrid.web.manager import UpiJob
    d = UpiJob(id="x", email="e@e", password="p").to_dict()
    assert "cycle_count" in d and d["cycle_count"] == 1


def t03_run_job_passes_params():
    assert "max_outer_cycles=self._max_outer_cycles" in MGR_SRC
    assert 'acquire_login_proxy=(' in MGR_SRC
    assert 'knobs["login_via_proxy"] else None' in MGR_SRC
    assert "job_timeout=effective_timeout" in MGR_SRC
    assert "effective_timeout = self._job_timeout * self._max_outer_cycles" in MGR_SRC


def t04_run_job_maps_cycle_and_proxy():
    assert "job.cycle_count = result.cycle_count" in MGR_SRC
    # RT C3 — sync proxy cycle cuối trước token export.
    assert "job._active_proxy = result.proxy_used" in MGR_SRC


def main() -> int:
    tests = [
        ("01 UpiJob.cycle_count default 1", t01_job_cycle_count_default),
        ("02 cycle_count trong to_dict() (RT C13)", t02_job_cycle_count_serialized),
        ("03 _run_job pass params + scaled timeout", t03_run_job_passes_params),
        ("04 map cycle_count + proxy_used sync (RT C3)", t04_run_job_maps_cycle_and_proxy),
    ]
    for label, fn in tests:
        _check(label, fn)
    print(f"\n--- summary: {PASSED} pass, {FAILED} fail ---", flush=True)
    return 0 if FAILED == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
