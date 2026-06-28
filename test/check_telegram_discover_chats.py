"""Bot group discovery — discover_chats one-shot getUpdates parse.

Chạy:
    .venv/bin/python test/check_telegram_discover_chats.py

Kiểm parse distinct group/supergroup/channel từ message + my_chat_member, loại
private, dedupe id, title fallback id; webhook active → warning; no_token →
warning; _call raise → warning code cố định (không rò payload); title strip
newline + clamp 128 (C7 defense-in-depth, escape thật ở UI).
"""
from __future__ import annotations

import asyncio
import sys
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


def _mk_notifier(token="123:ABC"):
    n = tg.TelegramNotifier()
    n.apply_settings({"telegram.bot_token": token} if token else {})
    return n


_UPDATES = {
    "result": [
        {"message": {"chat": {"id": -100111, "type": "group", "title": "Group A"}}},
        {"my_chat_member": {"chat": {"id": -100222, "type": "supergroup", "title": "Super B"}}},
        {"channel_post": {"chat": {"id": -100333, "type": "channel", "title": "Chan C"}}},
        {"message": {"chat": {"id": 555, "type": "private", "title": "nope"}}},  # loại
        {"message": {"chat": {"id": -100111, "type": "group", "title": "Group A dup"}}},  # dedupe
        {"message": {"chat": {"id": -100444, "type": "supergroup"}}},  # title None → fallback id
    ]
}


def t01_parse_distinct_filtered():
    async def run():
        n = _mk_notifier()

        async def fake_call(sess, method, *, data, multipart=None):
            if method == "getWebhookInfo":
                return {"ok": True, "result": {"url": ""}}
            return {"ok": True, **_UPDATES}

        n._call = fake_call
        old = _install_fake_curl()
        try:
            res = await n.discover_chats()
        finally:
            _restore(old)
        ids = {c["id"] for c in res["chats"]}
        assert ids == {"-100111", "-100222", "-100333", "-100444"}, ids
        assert "555" not in ids  # private loại
        assert len(res["chats"]) == 4  # dedupe -100111
        by = {c["id"]: c for c in res["chats"]}
        assert by["-100444"]["title"] == "-100444"  # fallback id
        assert by["-100222"]["type"] == "supergroup"
    asyncio.run(run())


def t02_webhook_active():
    async def run():
        n = _mk_notifier()

        async def fake_call(sess, method, *, data, multipart=None):
            return {"ok": True, "result": {"url": "https://hook.example/x"}}

        n._call = fake_call
        old = _install_fake_curl()
        try:
            res = await n.discover_chats()
        finally:
            _restore(old)
        assert res["warning"] == "webhook_active", res
        assert res["chats"] == []
    asyncio.run(run())


def t03_no_token():
    async def run():
        n = _mk_notifier(token=None)
        res = await n.discover_chats()
        assert res["warning"] == "no_token", res
        assert res["chats"] == []
    asyncio.run(run())


def t04_api_error_fixed_code():
    async def run():
        n = _mk_notifier()

        async def fake_call(sess, method, *, data, multipart=None):
            raise tg.TelegramNotifyError("getUpdates failed: HTTP 409 secret-leak-xyz")

        n._call = fake_call
        old = _install_fake_curl()
        try:
            res = await n.discover_chats()
        finally:
            _restore(old)
        assert res["warning"] == "api_error", res  # cố định, KHÔNG nội suy exc
        assert "secret-leak-xyz" not in str(res)  # không rò payload
        assert res["chats"] == []
    asyncio.run(run())


def t05_title_strip_and_clamp():
    async def run():
        n = _mk_notifier()
        evil = "<script>steal()</script>\nline2 " + "x" * 200

        async def fake_call(sess, method, *, data, multipart=None):
            if method == "getWebhookInfo":
                return {"ok": True, "result": {"url": ""}}
            return {"ok": True, "result": [
                {"message": {"chat": {"id": -1, "type": "group", "title": evil}}},
            ]}

        n._call = fake_call
        old = _install_fake_curl()
        try:
            res = await n.discover_chats()
        finally:
            _restore(old)
        title = res["chats"][0]["title"]
        assert "\n" not in title, "newline phải bị strip"
        assert len(title) <= 128, len(title)
    asyncio.run(run())


def main() -> int:
    tests = [
        ("01 parse distinct + filter private + dedupe + fallback", t01_parse_distinct_filtered),
        ("02 webhook active → warning", t02_webhook_active),
        ("03 no token → warning", t03_no_token),
        ("04 _call raise → api_error fixed code (no payload leak)", t04_api_error_fixed_code),
        ("05 title strip newline + clamp 128", t05_title_strip_and_clamp),
    ]
    for label, fn in tests:
        _check(label, fn)
    print(f"\n--- summary: {PASSED} pass, {FAILED} fail ---", flush=True)
    return 0 if FAILED == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
