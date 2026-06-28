"""Notifier multi-group routing — _worker_chat_ids list + per-group send.

Chạy:
    .venv/bin/python test/check_telegram_multi_group.py

Kiểm resolve-priority (worker_chat_ids list thắng legacy chat_id), fallback,
clean/distinct, notify_upi_qr/tag_worker_qr gửi đúng group được chỉ định,
set_credentials nhận list (live, không cần restart).
"""
from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT.parent))

from gpt_signup_hybrid.web import telegram_notifier as tg  # noqa: E402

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


class _FakeCurlMime:
    def __init__(self) -> None:
        self.parts: dict[str, object] = {}

    def addpart(self, *, name: str, **kwargs) -> None:
        self.parts[name] = kwargs.get("data")

    def close(self) -> None:
        return None


class _FakeAsyncSession:
    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


def _install_fake_curl():
    old_curl = sys.modules.get("curl_cffi")
    old_requests = sys.modules.get("curl_cffi.requests")
    curl_mod = types.ModuleType("curl_cffi")
    curl_mod.CurlMime = _FakeCurlMime
    requests_mod = types.ModuleType("curl_cffi.requests")
    requests_mod.AsyncSession = _FakeAsyncSession
    sys.modules["curl_cffi"] = curl_mod
    sys.modules["curl_cffi.requests"] = requests_mod
    return old_curl, old_requests


def _restore(name, old):
    if old is None:
        sys.modules.pop(name, None)
    else:
        sys.modules[name] = old


def _mk_notifier(**settings):
    n = tg.TelegramNotifier()
    base = {"upi.notify_enabled": True, "telegram.bot_token": "123:ABC"}
    base.update(settings)
    n.apply_settings(base)
    return n


def t01_worker_list():
    n = _mk_notifier(**{"telegram.worker_chat_ids": ["-1", "-2"]})
    assert n.worker_chat_ids == ["-1", "-2"]
    assert n.chat_id == "-1"


def t02_fallback_legacy():
    n = _mk_notifier(**{"telegram.chat_id": "-9"})
    assert n.worker_chat_ids == ["-9"]
    assert n.chat_id == "-9"


def t03_resolve_priority():
    n = _mk_notifier(**{
        "telegram.worker_chat_ids": ["-1", "-2"],
        "telegram.chat_id": "-9",
    })
    assert n.worker_chat_ids == ["-1", "-2"]  # list mới thắng legacy


def t04_clean():
    n = _mk_notifier(**{"telegram.worker_chat_ids": ["-1", "", " -2 "]})
    assert n.worker_chat_ids == ["-1", "-2"]


def t05_configured():
    n = _mk_notifier(**{"telegram.worker_chat_ids": ["-1"]})
    assert n.configured is True
    n2 = _mk_notifier(**{"telegram.worker_chat_ids": []})
    assert n2.configured is False


def t06_distinct():
    n = _mk_notifier(**{
        "telegram.worker_chat_ids": ["-1", "-2"],
        "telegram.admin_chat_id": "-1",
    })
    assert n.admin_chat_id is None  # admin trong worker list → bị set None


def t07_notify_upi_qr_chat_id():
    async def run():
        n = _mk_notifier(**{"telegram.worker_chat_ids": ["-1", "-2"]})
        calls = []

        async def fake_call(sess, method, *, data, multipart=None):
            calls.append((method, data, multipart))
            return {"ok": True, "result": {"message_id": 77}}

        n._call = fake_call
        qr = Path(tempfile.mkdtemp()) / "qr.png"
        qr.write_bytes(b"\x89PNG\r\n")
        old = _install_fake_curl()
        try:
            # gửi đúng group "-2"
            mid = await n.notify_upi_qr(
                email="a@b.com", qr_path=str(qr), qr_expires_at=1781622292,
                chat_id="-2",
            )
            assert mid == 77
            media = calls[0][2]
            assert media.parts["chat_id"] == b"-2", media.parts["chat_id"]
            # chat_id None → worker[0]
            calls.clear()
            await n.notify_upi_qr(
                email="a@b.com", qr_path=str(qr), qr_expires_at=1781622292,
            )
            assert calls[0][2].parts["chat_id"] == b"-1"
        finally:
            _restore("curl_cffi", old[0])
            _restore("curl_cffi.requests", old[1])

    asyncio.run(run())


def t08_tag_worker_qr_chat_id():
    async def run():
        n = _mk_notifier(**{"telegram.worker_chat_ids": ["-1", "-2"]})
        calls = []

        async def fake_send(data):
            calls.append(data)
            return {"ok": True}

        n._send_message = fake_send
        await n.tag_worker_qr(55, "plus", chat_id="-2")
        assert calls[0]["chat_id"] == "-2"
        assert calls[0]["reply_to_message_id"] == 55
        calls.clear()
        await n.tag_worker_qr(55, "plus")  # fallback worker[0]
        assert calls[0]["chat_id"] == "-1"

    asyncio.run(run())


def t09_set_credentials_list():
    n = tg.TelegramNotifier()
    n.set_credentials("123:ABC", ["-1", "-2"], "-9")
    assert n.worker_chat_ids == ["-1", "-2"]
    assert n.admin_chat_id == "-9"


def main() -> int:
    tests = [
        ("01 worker_chat_ids list", t01_worker_list),
        ("02 fallback legacy chat_id", t02_fallback_legacy),
        ("03 resolve-priority list wins", t03_resolve_priority),
        ("04 clean strip/drop-empty", t04_clean),
        ("05 configured needs worker", t05_configured),
        ("06 distinct admin removed from worker", t06_distinct),
        ("07 notify_upi_qr chat_id routing", t07_notify_upi_qr_chat_id),
        ("08 tag_worker_qr chat_id routing", t08_tag_worker_qr_chat_id),
        ("09 set_credentials accepts list", t09_set_credentials_list),
    ]
    for label, fn in tests:
        _check(label, fn)
    print(f"\n--- summary: {PASSED} pass, {FAILED} fail ---", flush=True)
    return 0 if FAILED == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
