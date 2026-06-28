"""Telegram per-group tally — 1 message/group/batch, edit-in-place.

Chạy:
    .venv/bin/python test/check_telegram_group_tally.py

Kiểm update_group_tally (send khi message_id None / edit khi có id / fallback
send khi edit raise TelegramNotifyError), manager _push_group_tally
(set+reuse _tally_msg_id, reset xóa), C3 per-group lock serialize concurrent.
"""
from __future__ import annotations

import asyncio
import sys
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT.parent))

from gpt_signup_hybrid.web import telegram_notifier as tg  # noqa: E402
from gpt_signup_hybrid.web.manager import UpiJobManager  # noqa: E402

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


class _FakeAsyncSession:
    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


def _install_fake_curl():
    old = sys.modules.get("curl_cffi.requests")
    mod = types.ModuleType("curl_cffi.requests")
    mod.AsyncSession = _FakeAsyncSession
    sys.modules["curl_cffi.requests"] = mod
    return old


def _restore(old):
    if old is None:
        sys.modules.pop("curl_cffi.requests", None)
    else:
        sys.modules["curl_cffi.requests"] = old


def _mk_notifier():
    n = tg.TelegramNotifier()
    n.apply_settings({
        "upi.notify_enabled": True,
        "telegram.bot_token": "123:ABC",
        "telegram.worker_chat_ids": ["g1", "g2"],
    })
    return n


def t01_send_when_no_message_id():
    async def run():
        n = _mk_notifier()
        calls = []

        async def fake_call(sess, method, *, data, multipart=None):
            calls.append((method, data))
            return {"ok": True, "result": {"message_id": 100}}

        n._call = fake_call
        old = _install_fake_curl()
        try:
            mid = await n.update_group_tally("g1", {"plus": 1, "expired": 0, "error": 0})
            assert mid == 100, mid
            assert calls[0][0] == "sendMessage", calls
            assert calls[0][1]["chat_id"] == "g1"
        finally:
            _restore(old)
    asyncio.run(run())


def t02_edit_when_message_id():
    async def run():
        n = _mk_notifier()
        calls = []

        async def fake_call(sess, method, *, data, multipart=None):
            calls.append((method, data))
            return {"ok": True, "result": {"message_id": 42}}

        n._call = fake_call
        old = _install_fake_curl()
        try:
            mid = await n.update_group_tally(
                "g1", {"plus": 2, "expired": 1, "error": 0}, message_id=42
            )
            assert mid == 42, mid
            assert calls[0][0] == "editMessageText", calls
            assert calls[0][1]["message_id"] == 42
        finally:
            _restore(old)
    asyncio.run(run())


def t03_edit_fail_fallback_send():
    async def run():
        n = _mk_notifier()
        calls = []

        async def fake_call(sess, method, *, data, multipart=None):
            calls.append(method)
            if method == "editMessageText":
                raise tg.TelegramNotifyError("message to edit not found")
            return {"ok": True, "result": {"message_id": 200}}

        n._call = fake_call
        old = _install_fake_curl()
        try:
            mid = await n.update_group_tally(
                "g1", {"plus": 1, "expired": 0, "error": 0}, message_id=99
            )
            assert mid == 200, mid
            assert calls == ["editMessageText", "sendMessage"], calls
        finally:
            _restore(old)
    asyncio.run(run())


def t04_manager_push_sets_and_reuses_id():
    async def run():
        tg.get_telegram_notifier().apply_settings({
            "upi.notify_enabled": True,
            "telegram.bot_token": "123:ABC",
            "telegram.worker_chat_ids": ["g1"],
        })
        um = UpiJobManager()
        um._batch_stats["g1"] = {"plus": 1, "expired": 0, "error": 0}
        seen = []

        async def fake_update(chat_id, stats, *, message_id=None, log=None):
            seen.append(message_id)
            return 55

        tg.get_telegram_notifier().update_group_tally = fake_update
        await um._push_group_tally("g1")
        assert um._tally_msg_id["g1"] == 55, um._tally_msg_id
        await um._push_group_tally("g1")
        assert seen == [None, 55], seen  # lần 2 reuse id
        um._reset_batch_stats()
        assert "g1" not in um._tally_msg_id
    asyncio.run(run())


def t05_lock_serializes_concurrent():
    async def run():
        tg.get_telegram_notifier().apply_settings({
            "upi.notify_enabled": True,
            "telegram.bot_token": "123:ABC",
            "telegram.worker_chat_ids": ["g1"],
        })
        um = UpiJobManager()
        um._batch_stats["g1"] = {"plus": 1, "expired": 0, "error": 0}
        methods = []

        async def fake_call(sess, method, *, data, multipart=None):
            methods.append(method)
            await asyncio.sleep(0.05)  # giữ lock đủ lâu để task 2 phải chờ
            return {"ok": True, "result": {"message_id": 77}}

        n = tg.get_telegram_notifier()
        n.__dict__.pop("update_group_tally", None)  # bỏ stub instance từ t04
        n._call = fake_call
        old = _install_fake_curl()
        try:
            await asyncio.gather(um._push_group_tally("g1"), um._push_group_tally("g1"))
            assert methods.count("sendMessage") == 1, methods  # chỉ 1 message duy nhất
            assert methods.count("editMessageText") == 1, methods
        finally:
            _restore(old)
    asyncio.run(run())


def main() -> int:
    tests = [
        ("01 send when message_id None", t01_send_when_no_message_id),
        ("02 edit when message_id set", t02_edit_when_message_id),
        ("03 edit fail → fallback send", t03_edit_fail_fallback_send),
        ("04 manager push sets + reuses id, reset clears", t04_manager_push_sets_and_reuses_id),
        ("05 per-group lock serializes concurrent (no spam)", t05_lock_serializes_concurrent),
    ]
    for label, fn in tests:
        _check(label, fn)
    print(f"\n--- summary: {PASSED} pass, {FAILED} fail ---", flush=True)
    return 0 if FAILED == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
