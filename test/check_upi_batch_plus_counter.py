"""Per-group batch counter — Plus/Expired/Error mỗi worker group mỗi batch.

Chạy:
    .venv/bin/python test/check_upi_batch_plus_counter.py

Kiểm _record_batch_outcome (count + dedupe job_id + group=None→worker[0]),
epoch guard chống late-outcome xuyên batch, reset lifecycle (add_jobs idle /
stop_all / clear_finished), _broadcast_gate payload per-group + totals theo
group hiện tại (orphan group không cộng vào total).
"""
from __future__ import annotations

import asyncio
import sys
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


def _setup(groups):
    n = get_telegram_notifier()
    n.apply_settings({
        "upi.notify_enabled": True,
        "telegram.bot_token": "123:ABC",
        "telegram.worker_chat_ids": list(groups),
        "telegram.admin_chat_id": None,
    })
    um = UpiJobManager()
    um._ensure_workers = lambda: None  # tránh create_task ngoài loop
    return um


def t01_count_plus():
    um = _setup(["g1", "g2"])
    g = um._record_batch_outcome("g1", "j1", "plus", um._batch_epoch)
    assert g == "g1", g
    assert um._batch_stats["g1"]["plus"] == 1, um._batch_stats


def t02_dedupe_job_id():
    um = _setup(["g1"])
    e = um._batch_epoch
    um._record_batch_outcome("g1", "j1", "plus", e)
    um._record_batch_outcome("g1", "j1", "expired", e)  # cùng job đổi outcome
    assert um._batch_stats["g1"]["plus"] == 0, um._batch_stats
    assert um._batch_stats["g1"]["expired"] == 1, um._batch_stats


def t03_group_none_to_worker0():
    um = _setup(["gA", "gB"])
    g = um._record_batch_outcome(None, "j1", "plus", um._batch_epoch)
    assert g == "gA", g
    assert um._batch_stats["gA"]["plus"] == 1


def t04_invalid_outcome_ignored():
    um = _setup(["g1"])
    assert um._record_batch_outcome("g1", "j1", "queued", um._batch_epoch) is None
    assert um._batch_stats == {}


def t05_epoch_guard_late_outcome():
    um = _setup(["g1"])
    old = um._batch_epoch
    um._record_batch_outcome("g1", "j1", "plus", old)
    um._reset_batch_stats()              # epoch++
    assert um._batch_epoch == old + 1
    # outcome treo của batch cũ (epoch cũ) fire sau reset → KHÔNG đếm
    res = um._record_batch_outcome("g1", "j2", "plus", old)
    assert res is None, res
    assert um._batch_stats == {}, um._batch_stats


def t06_reset_on_add_jobs_idle():
    um = _setup(["g1"])
    # batch cũ có stats; mọi job hiện tại terminal → add_jobs reset
    um.jobs["old"] = UpiJob(id="old", email="x@y.com", password="p", status="success")
    um._record_batch_outcome("g1", "j1", "plus", um._batch_epoch)
    e0 = um._batch_epoch
    um.add_jobs(["a@b.com|p"])
    assert um._batch_stats == {}, um._batch_stats
    assert um._batch_epoch == e0 + 1


def t07_no_reset_when_batch_running():
    um = _setup(["g1"])
    um.jobs["run"] = UpiJob(id="run", email="x@y.com", password="p", status="running")
    um._record_batch_outcome("g1", "j1", "plus", um._batch_epoch)
    e0 = um._batch_epoch
    um.add_jobs(["a@b.com|p"])  # còn job running → KHÔNG reset (cùng batch)
    assert um._batch_stats["g1"]["plus"] == 1, um._batch_stats
    assert um._batch_epoch == e0


def t08_reset_on_stop_all():
    async def run():
        um = _setup(["g1"])
        um._record_batch_outcome("g1", "j1", "plus", um._batch_epoch)
        e0 = um._batch_epoch
        await um.stop_all()
        assert um._batch_stats == {}, um._batch_stats
        assert um._batch_epoch == e0 + 1
    asyncio.run(run())


def t09_reset_on_clear_finished():
    um = _setup(["g1"])
    um.jobs["done"] = UpiJob(id="done", email="x@y.com", password="p", status="success")
    um.order.append("done")
    um._record_batch_outcome("g1", "j1", "plus", um._batch_epoch)
    e0 = um._batch_epoch
    um.clear_finished()
    assert um._batch_stats == {}, um._batch_stats
    assert um._batch_epoch == e0 + 1


def t10_broadcast_payload_per_group_and_totals():
    um = _setup(["g1", "g2"])
    events = []
    um._broadcast = lambda ev: events.append(ev)
    um._record_batch_outcome("g1", "j1", "plus", um._batch_epoch)
    um._record_batch_outcome("g2", "j2", "expired", um._batch_epoch)
    um._record_batch_outcome("g1", "j3", "error", um._batch_epoch)
    ev = events[-1]
    assert ev["type"] == "gate"
    by = {g["chat_id"]: g for g in ev["groups"]}
    assert by["g1"]["plus"] == 1 and by["g1"]["error"] == 1, by
    assert by["g2"]["expired"] == 1, by
    assert ev["plus_total"] == 1, ev
    assert ev["expired_total"] == 1 and ev["error_total"] == 1, ev


def t11_totals_exclude_orphan_group():
    # group bị xóa khỏi config mid-batch → stats orphan không vào total
    um = _setup(["g1", "g2"])
    um._record_batch_outcome("g1", "j1", "plus", um._batch_epoch)
    um._record_batch_outcome("g2", "j2", "plus", um._batch_epoch)
    # gỡ g2 khỏi worker list
    get_telegram_notifier().apply_settings({"telegram.worker_chat_ids": ["g1"]})
    events = []
    um._broadcast = lambda ev: events.append(ev)
    um._broadcast_gate()
    ev = events[-1]
    assert ev["plus_total"] == 1, ev  # chỉ g1; g2 orphan không cộng
    assert [g["chat_id"] for g in ev["groups"]] == ["g1"], ev


def main() -> int:
    tests = [
        ("01 count plus", t01_count_plus),
        ("02 dedupe job_id (transition trừ cũ cộng mới)", t02_dedupe_job_id),
        ("03 group None → worker[0]", t03_group_none_to_worker0),
        ("04 invalid outcome ignored", t04_invalid_outcome_ignored),
        ("05 epoch guard drops late batch outcome", t05_epoch_guard_late_outcome),
        ("06 reset on add_jobs when idle", t06_reset_on_add_jobs_idle),
        ("07 no reset when batch still running", t07_no_reset_when_batch_running),
        ("08 reset on stop_all", t08_reset_on_stop_all),
        ("09 reset on clear_finished", t09_reset_on_clear_finished),
        ("10 broadcast payload per-group + totals", t10_broadcast_payload_per_group_and_totals),
        ("11 totals exclude orphan group", t11_totals_exclude_orphan_group),
    ]
    for label, fn in tests:
        _check(label, fn)
    print(f"\n--- summary: {PASSED} pass, {FAILED} fail ---", flush=True)
    return 0 if FAILED == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
