"""Phase 5 — UI wiring cho re-login cycles input + cycle badge.

Chạy:
    .venv/bin/python test/check_upi_cycle_badge_ui.py

Grep-assert: index.html có input; upi.js có state/dom/handler/snapshot/badge.
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

HTML = (ROOT / "web" / "static" / "index.html").read_text(encoding="utf-8")
JS = (ROOT / "web" / "static" / "upi.js").read_text(encoding="utf-8")

PASSED = 0
FAILED = 0


def _check(label: str, ok: bool) -> None:
    global PASSED, FAILED
    if ok:
        print(f"[PASS] {label}", flush=True)
        PASSED += 1
    else:
        print(f"[FAIL] {label}", flush=True)
        FAILED += 1


def main() -> int:
    _check("01 index.html input upi-max-outer-cycles", 'id="upi-max-outer-cycles"' in HTML)
    _check("02 upi.js state.maxOuterCycles", "maxOuterCycles: 2" in JS)
    _check("03 upi.js dom ref", "maxOuterCycles:$('upi-max-outer-cycles')" in JS)
    _check("04 upi.js POST max_outer_cycles", "max_outer_cycles: val" in JS)
    _check("05 upi.js snapshot load", "snap.max_outer_cycles" in JS)
    _check("06 upi.js badge upi-cycle-badge", "upi-cycle-badge" in JS)
    _check("07 upi.js badge gate cycle_count > 1", "j.cycle_count > 1" in JS)
    print(f"\n--- summary: {PASSED} pass, {FAILED} fail ---", flush=True)
    return 0 if FAILED == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
