"""Integration e2e — 2 worker group × limit 1, rolling window full-cycle.

Chạy:
    .venv/bin/python test/check_upi_multi_group_e2e.py

Giả lập 2 group × max_live_qr=1 (capacity=2), đẩy 3 job qua _notify_telegram:
- job1 → group A, job2 → group B (least-loaded balance)
- capacity đầy 2/2 → job3 block ở gate
- 1 QR hết hạn nhả slot → job3 unblock
Notifier stub (không network).
"""
from __future__ import annotations

import asyncio
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT.parent))

from gpt_signup_hybrid.web.manager import UpiJobManager, UpiJob  # noqa: E402
from gpt_signup_hybrid.web.telegram_notifier import (  # noqa: E402
    get_telegram_notifier,
)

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


def _stub_notifier(captured):
    n = get_telegram_notifier()
    n.apply_settings({
        "upi.notify_enabled": True,
        "telegram.bot_token": "123:ABC",
        "telegram.worker_chat_ids": ["-1", "-2"],
        "telegram.admin_chat_id": None,
    })
    counter = {"mid": 100}

    async def fake_notify(*, email, qr_path, qr_expires_at, chat_id=None, log=None):
        counter["mid"] += 1
        captured.append((email, chat_id, counter["mid"]))
        return counter["mid"]

    n.notify_upi_qr = fake_notify
    return n


def _mk_job(jid, expires_in):
    job = UpiJob(id=jid, email=f"{jid}@b.com", password="p")
    job.qr_path = "x.png"
    job.qr_expires_at = int(time.time()) + expires_in
    return job


def t01_full_cycle_block_then_rolling_unblock():
    async def run():
        captured = []
        _stub_notifier(captured)
        um = UpiJobManager()
        um.set_max_live_qr(1)  # capacity = 2 group × 1 = 2
        um._schedule_plus_check = lambda job: None

        # job1 → group least-loaded "-1"
        j1 = _mk_job("j1", 2)  # hết hạn ~2s để test rolling (margin > block-check)
        await um._notify_telegram(j1)
        # job2 → group "-2" (balance)
        j2 = _mk_job("j2", 100)
        await um._notify_telegram(j2)

        assert um._live_qr_by_group == {"-1": 1, "-2": 1}, um._live_qr_by_group
        assert j1._tg_worker_chat_id == "-1"
        assert j2._tg_worker_chat_id == "-2"

        # capacity đầy 2/2 → gate block job kế
        try:
            await asyncio.wait_for(um._await_qr_slot(), timeout=0.3)
            raise AssertionError("gate phải block khi 2/2 đầy")
        except asyncio.TimeoutError:
            pass

        # j1 QR hết hạn (~2s) → nhả slot → gate unblock
        await asyncio.wait_for(um._await_qr_slot(), timeout=3.0)
        assert um._live_qr_by_group.get("-1", 0) == 0, um._live_qr_by_group

        um._cancel_all_qr_expiry()
    asyncio.run(run())


def main() -> int:
    tests = [
        ("01 2-group capacity block + rolling unblock + balance",
         t01_full_cycle_block_then_rolling_unblock),
    ]
    for label, fn in tests:
        _check(label, fn)
    print(f"\n--- summary: {PASSED} pass, {FAILED} fail ---", flush=True)
    return 0 if FAILED == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
