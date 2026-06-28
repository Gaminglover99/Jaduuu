"""Manager gate + rolling window — per-group live-QR counting.

Chạy:
    .venv/bin/python test/check_upi_live_qr_gate.py

Kiểm _pick_group (least-loaded tự cân bằng), _await_qr_slot gate block/unblock,
acquire/release slot (rolling window theo slot-id), expiry timer, cleanup hooks,
cancel-while-parked re-enqueue, capacity recompute khi group list đổi.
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


def _setup(groups, max_live_qr):
    n = get_telegram_notifier()
    n.apply_settings({
        "upi.notify_enabled": True,
        "telegram.bot_token": "123:ABC",
        "telegram.worker_chat_ids": list(groups),
        "telegram.admin_chat_id": None,
    })
    um = UpiJobManager()
    um.set_max_live_qr(max_live_qr)
    return um, n


def t01_gate_off():
    async def run():
        um, _ = _setup(["-1"], 0)
        # max_live_qr==0 → return ngay, không block
        await asyncio.wait_for(um._await_qr_slot(), timeout=0.5)
        assert um._pick_group() is None
    asyncio.run(run())


def t02_pick_least_loaded():
    um, _ = _setup(["-1", "-2"], 5)
    um._live_qr_by_group = {"-1": 2, "-2": 0}
    assert um._pick_group() == "-2"


def t03_pick_self_balance():
    um, _ = _setup(["-1", "-2"], 5)
    um._live_qr_by_group = {"-1": 1, "-2": 1}
    # tie → list-order "-1"; sau khi -1 tăng → lần sau pick "-2"
    g1 = um._pick_group()
    assert g1 == "-1"
    um._live_qr_by_group["-1"] += 1
    assert um._pick_group() == "-2"


def t04_pick_all_full_still_returns():
    um, _ = _setup(["-1", "-2"], 1)
    um._live_qr_by_group = {"-1": 1, "-2": 1}
    # Option A: vẫn trả least-loaded kể cả khi đầy (gate đầu loop mới chặn)
    assert um._pick_group() in ("-1", "-2")


def t05_acquire_slot():
    async def run():
        um, _ = _setup(["-1", "-2"], 5)
        um._schedule_plus_check = lambda job: None
        n = get_telegram_notifier()

        async def fake_notify(*, email, qr_path, qr_expires_at, chat_id=None, log=None):
            return 999

        n.notify_upi_qr = fake_notify
        job = UpiJob(id="j1", email="a@b.com", password="p")
        job.qr_path = "x.png"
        job.qr_expires_at = int(time.time()) + 100
        await um._notify_telegram(job)
        assert um._live_qr_by_group.get("-1") == 1, um._live_qr_by_group
        assert job._tg_worker_chat_id == "-1"
        um._cancel_all_qr_expiry()
    asyncio.run(run())


def t06_no_count_when_expiry_none():
    async def run():
        um, _ = _setup(["-1", "-2"], 5)
        um._schedule_plus_check = lambda job: None
        n = get_telegram_notifier()

        async def fake_notify(*, email, qr_path, qr_expires_at, chat_id=None, log=None):
            return 999

        n.notify_upi_qr = fake_notify
        job = UpiJob(id="j2", email="a@b.com", password="p")
        job.qr_path = "x.png"
        job.qr_expires_at = None  # không tính slot
        await um._notify_telegram(job)
        assert sum(um._live_qr_by_group.values()) == 0
        assert job._tg_worker_chat_id is None
    asyncio.run(run())


def t07_expiry_release():
    async def run():
        um, _ = _setup(["-1"], 5)
        job = UpiJob(id="j3", email="a@b.com", password="p")
        job.qr_expires_at = int(time.time()) + 1
        await um._acquire_qr_slot(job, "-1", 5)
        assert um._live_qr_by_group["-1"] == 1
        await asyncio.sleep(1.4)
        assert um._live_qr_by_group["-1"] == 0, um._live_qr_by_group
        assert um._qr_expiry_tasks == {}
    asyncio.run(run())


def t08_gate_block_unblock():
    async def run():
        um, _ = _setup(["-1"], 1)
        um._live_qr_by_group = {"-1": 1}
        um._qr_slots = {"j:1": ("j", "-1")}
        # full → block
        try:
            await asyncio.wait_for(um._await_qr_slot(), timeout=0.3)
            raise AssertionError("gate phải block khi đầy")
        except asyncio.TimeoutError:
            pass

        async def releaser():
            await asyncio.sleep(0.1)
            await um._release_slot("j:1")

        asyncio.create_task(releaser())
        # release → unblock trong timeout
        await asyncio.wait_for(um._await_qr_slot(), timeout=1.5)
    asyncio.run(run())


def t09_cleanup_remove_job():
    async def run():
        um, _ = _setup(["-1"], 5)
        job = UpiJob(id="j4", email="a@b.com", password="p")
        job.qr_expires_at = int(time.time()) + 100
        await um._acquire_qr_slot(job, "-1", 7)
        um.jobs["j4"] = job
        um.order.append("j4")
        assert um._live_qr_by_group["-1"] == 1
        slot_id = "j4:7"
        task = um._qr_expiry_tasks.get(slot_id)
        um.remove_job("j4")
        assert um._live_qr_by_group.get("-1", 0) == 0
        assert slot_id not in um._qr_expiry_tasks
        await asyncio.sleep(0.05)  # để task xử lý cancel
        assert task is None or task.cancelled() or task.done()
    asyncio.run(run())


def t10_capacity_recompute_on_shrink():
    async def run():
        um, n = _setup(["-1", "-2"], 1)
        # capacity = 2 group × 1 = 2; live 2 → full
        um._live_qr_by_group = {"-1": 1, "-2": 1}
        um._qr_slots = {"a:1": ("a", "-1"), "b:1": ("b", "-2")}
        try:
            await asyncio.wait_for(um._await_qr_slot(), timeout=0.3)
            raise AssertionError("full 2/2 phải block")
        except asyncio.TimeoutError:
            pass
        # bỏ group -2 → capacity = 1 group × 1 = 1; live counted chỉ -1 = 1 → vẫn full
        n.apply_settings({"telegram.worker_chat_ids": ["-1"]})
        try:
            await asyncio.wait_for(um._await_qr_slot(), timeout=0.3)
            raise AssertionError("còn 1 group đầy vẫn block")
        except asyncio.TimeoutError:
            pass
        # bỏ luôn group -1 → 0 group → gate không chặn (return)
        n.apply_settings({"telegram.worker_chat_ids": []})
        await asyncio.wait_for(um._await_qr_slot(), timeout=0.5)
    asyncio.run(run())


def t11_cancel_while_parked_requeue():
    async def run():
        um, _ = _setup(["-1"], 1)
        blocked = asyncio.Event()

        async def block_gate():
            blocked.set()
            await asyncio.sleep(3600)

        um._await_qr_slot = block_gate
        um._run_job = lambda job: asyncio.sleep(0)  # no-op (không dùng tới)
        job = UpiJob(id="j5", email="a@b.com", password="p", status="queued")
        um.jobs["j5"] = job
        um.order.append("j5")
        um._ensure_workers()
        um._job_queue.put_nowait("j5")
        await asyncio.wait_for(blocked.wait(), timeout=1.0)
        for w in um._workers:
            w.cancel()
        await asyncio.sleep(0.05)
        assert um._job_queue.qsize() == 1, "job phải được re-enqueue khi cancel lúc park"
    asyncio.run(run())


def t12_two_waiters_unblock():
    async def run():
        um, _ = _setup(["-1"], 2)  # capacity = 2
        um._live_qr_by_group = {"-1": 2}
        um._qr_slots = {"a:1": ("a", "-1"), "b:1": ("b", "-1")}
        w1 = asyncio.create_task(um._await_qr_slot())
        w2 = asyncio.create_task(um._await_qr_slot())
        await asyncio.sleep(0.1)
        assert not w1.done() and not w2.done()
        # 1 release → capacity còn chỗ (1<2) → notify_all đánh thức cả 2
        await um._release_slot("a:1")
        await asyncio.wait_for(asyncio.gather(w1, w2), timeout=1.0)
    asyncio.run(run())


def t13_stop_all_cancels_expiry():
    async def run():
        um, _ = _setup(["-1"], 5)
        for i in (1, 2):
            job = UpiJob(id=f"s{i}", email="a@b.com", password="p")
            job.qr_expires_at = int(time.time()) + 7200
            await um._acquire_qr_slot(job, "-1", i)
        assert um._live_qr_by_group["-1"] == 2
        assert len(um._qr_expiry_tasks) == 2
        await um.stop_all()
        assert um._qr_expiry_tasks == {}
        assert sum(um._live_qr_by_group.values()) == 0
    asyncio.run(run())


def main() -> int:
    tests = [
        ("01 gate off when max_live_qr==0", t01_gate_off),
        ("02 pick least-loaded", t02_pick_least_loaded),
        ("03 pick self-balance (no round-robin state)", t03_pick_self_balance),
        ("04 pick all-full still returns group", t04_pick_all_full_still_returns),
        ("05 acquire slot via _notify_telegram", t05_acquire_slot),
        ("06 no count when qr_expires_at None", t06_no_count_when_expiry_none),
        ("07 expiry release (rolling)", t07_expiry_release),
        ("08 gate block then unblock on release", t08_gate_block_unblock),
        ("09 cleanup remove_job releases slot", t09_cleanup_remove_job),
        ("10 capacity recompute on group shrink", t10_capacity_recompute_on_shrink),
        ("11 cancel while parked re-enqueues", t11_cancel_while_parked_requeue),
        ("12 two waiters unblock on release", t12_two_waiters_unblock),
        ("13 stop_all cancels expiry + zero live", t13_stop_all_cancels_expiry),
    ]
    for label, fn in tests:
        _check(label, fn)
    print(f"\n--- summary: {PASSED} pass, {FAILED} fail ---", flush=True)
    return 0 if FAILED == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
