"""Check Telegram 2-group + one-shot UPI Plus-check (không gọi network).

Chạy:
    python3 test/check_telegram_upi_feature.py
"""
from __future__ import annotations

import asyncio
import importlib.util
import inspect
import os
import sys
import tempfile
import time
import types
from pathlib import Path

from pydantic import ValidationError

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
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


def _check_async(label: str, fn) -> None:
    _check(label, lambda: asyncio.run(fn()))


def _expect_raise(fn, exc_types=(Exception,)) -> None:
    try:
        fn()
    except exc_types:
        return
    raise AssertionError("expected raise, none raised")


def _load_module(name: str, rel_path: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def t01_settings_keys_and_types() -> None:
    from gpt_signup_hybrid.db.repositories import (
        RepositoryError,
        _EXACT_KEYS,
        _validate_type_constraint,
    )

    assert "telegram.admin_chat_id" in _EXACT_KEYS
    assert "upi.plus_check_delay" in _EXACT_KEYS
    for value in ("-100123", None):
        _validate_type_constraint("telegram.admin_chat_id", value)
    for value in (0, 60, 3600):
        _validate_type_constraint("upi.plus_check_delay", value)
    for value in (123, "x" * 65):
        _expect_raise(
            lambda value=value: _validate_type_constraint("telegram.admin_chat_id", value),
            (RepositoryError,),
        )
    for value in (True, False, -1, 3601, "60"):
        _expect_raise(
            lambda value=value: _validate_type_constraint("upi.plus_check_delay", value),
            (RepositoryError,),
        )
    _validate_type_constraint("telegram.chat_id", "123")
    _validate_type_constraint("upi.notify_enabled", True)

    from gpt_signup_hybrid.db.engine import DatabaseEngine
    from gpt_signup_hybrid.db.repositories import SettingsRepository

    assert "conn=conn" in inspect.getsource(SettingsRepository._do_set)
    assert "conn=conn" in inspect.getsource(SettingsRepository._do_bulk_set)

    db_path = os.path.join(tempfile.mkdtemp(), "settings.db")
    repo = SettingsRepository(DatabaseEngine(db_path=db_path))
    repo.bulk_set({
        "telegram.chat_id": "-100worker",
        "telegram.admin_chat_id": "-100admin",
        "upi.plus_check_delay": 120,
    })
    assert repo.get("telegram.admin_chat_id") == "-100admin"
    assert repo.get("upi.plus_check_delay") == 120
    _expect_raise(
        lambda: repo.bulk_set({"telegram.admin_chat_id": "-100worker"}),
        (RepositoryError,),
    )
    _expect_raise(
        lambda: repo.set("telegram.chat_id", "-100admin"),
        (RepositoryError,),
    )


def t02_existing_qr_helpers() -> None:
    from gpt_signup_hybrid.web import upi_runner
    synthetic = [{
        "source": "confirm:qr_code",
        "path": "$.next_action.upi_handle_redirect_or_display_qr_code.qr_code",
        "kind": "key",
        "value": {
            "expires_at": 1781622292,
            "image_url_png": "https://qr.stripe.com/x.png",
        },
    }]
    assert upi_runner._find_qr_expires_at(synthetic) == 1781622292
    assert upi_runner._find_qr_expires_at([{"value": {"expires_at": 123}}]) is None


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


def _install_fake_curl_modules() -> tuple[object | None, object | None]:
    old_curl = sys.modules.get("curl_cffi")
    old_requests = sys.modules.get("curl_cffi.requests")
    curl_mod = types.ModuleType("curl_cffi")
    curl_mod.CurlMime = _FakeCurlMime
    requests_mod = types.ModuleType("curl_cffi.requests")
    requests_mod.AsyncSession = _FakeAsyncSession
    sys.modules["curl_cffi"] = curl_mod
    sys.modules["curl_cffi.requests"] = requests_mod
    return old_curl, old_requests


def _restore_module(name: str, old: object | None) -> None:
    if old is None:
        sys.modules.pop(name, None)
    else:
        sys.modules[name] = old


async def t03_notifier_routes_and_formats() -> None:
    tg = _load_module("telegram_notifier_standalone", "web/telegram_notifier.py")
    assert tg._fmt_amount(2000) == "₹20.00"
    assert " VN" in tg._fmt_expiry(1781622292)
    assert " IN" in tg._fmt_expiry(1781622292)

    notifier = tg.TelegramNotifier()
    notifier.apply_settings({
        "upi.notify_enabled": True,
        "telegram.bot_token": "123:ABC",
        "telegram.chat_id": "-100worker",
        "telegram.admin_chat_id": "-100admin",
    })
    assert notifier.configured
    assert notifier.chat_id == "-100worker"
    assert notifier.admin_chat_id == "-100admin"
    notifier.set_credentials("123:ABC", "-100worker")
    assert notifier.admin_chat_id == "-100admin"

    unsafe_notifier = tg.TelegramNotifier()
    unsafe_notifier.apply_settings({
        "upi.notify_enabled": True,
        "telegram.bot_token": "123:ABC",
        "telegram.chat_id": "-100same",
        "telegram.admin_chat_id": "-100same",
    })
    assert unsafe_notifier.configured
    assert unsafe_notifier.admin_chat_id is None

    calls: list[tuple[str, dict, object | None]] = []
    next_message_id = 123

    async def fake_call(sess, method, *, data, multipart=None):
        calls.append((method, data, multipart))
        return {"ok": True, "result": {"message_id": next_message_id}}

    notifier._call = fake_call
    old_curl, old_requests = _install_fake_curl_modules()
    try:
        message_id = await notifier.notify_upi_qr(
            email="abc<def@example.com",
            qr_path=str(Path(__file__)),
            qr_expires_at=1781622292,
        )
        assert message_id == 123
        assert [item[0] for item in calls] == ["sendPhoto"]
        media = calls[0][2]
        assert isinstance(media, _FakeCurlMime)
        assert media.parts["chat_id"] == b"-100worker"

        calls.clear()
        next_message_id = 0
        assert await notifier.notify_upi_qr(
            email="zero@example.com",
            qr_path=str(Path(__file__)),
            qr_expires_at=1781622292,
        ) == 0

        calls.clear()
        await notifier.tag_worker_qr(123, "plus")
        await notifier.tag_worker_qr(123, "expired")
        await notifier.tag_worker_qr(123, "error")
        assert all(call[1]["chat_id"] == "-100worker" for call in calls)
        assert all(call[1]["reply_to_message_id"] == 123 for call in calls)
        assert "Plus" in calls[0][1]["text"]
        assert "Hết hạn" in calls[1][1]["text"]
        assert "Không kiểm tra được" in calls[2][1]["text"]

        calls.clear()
        await notifier.notify_admin_combo("a@b.c", "p<&", None)
        assert calls[0][1]["chat_id"] == "-100admin"
        assert calls[0][1]["text"] == "<pre>a@b.c|p&lt;&amp;|</pre>"

        calls.clear()
        notifier.set_credentials("123:ABC", "-100worker", None)
        assert await notifier.notify_admin_combo("a@b.c", "pw", None) is False
        assert calls == []
    finally:
        _restore_module("curl_cffi", old_curl)
        _restore_module("curl_cffi.requests", old_requests)


async def t04_notifier_skip_contract() -> None:
    tg = _load_module("telegram_notifier_skip", "web/telegram_notifier.py")
    notifier = tg.TelegramNotifier()
    assert await notifier.notify_upi_qr(
        email="a@b.c", qr_path=None, qr_expires_at=None
    ) is None
    notifier.set_enabled(True)
    assert await notifier.notify_upi_qr(
        email="a@b.c", qr_path=None, qr_expires_at=None
    ) is None
    notifier.set_credentials("123:ABC", "worker", None)
    assert await notifier.notify_upi_qr(
        email="a@b.c", qr_path=None, qr_expires_at=None
    ) is None


class _FakeNotifier:
    def __init__(self, *, fail_tag: bool = False) -> None:
        self.tags: list[tuple[int, str]] = []
        self.combos: list[tuple[str, str, str | None]] = []
        self.tallies: list[tuple[str, dict]] = []
        self.fail_tag = fail_tag
        # Manager đọc các thuộc tính này trong plus-check (counter + tally).
        self.enabled = True
        self.worker_chat_ids: list[str] = []

    async def tag_worker_qr(self, message_id, outcome, *, chat_id=None, log=None):
        if self.fail_tag:
            raise RuntimeError("tag down")
        self.tags.append((message_id, outcome))

    async def notify_admin_combo(self, email, password, secret, *, log=None):
        self.combos.append((email, password, secret))

    async def update_group_tally(self, chat_id, stats, *, message_id=None, log=None):
        self.tallies.append((chat_id, dict(stats)))
        return message_id or 1


_DEFAULT_EXPIRY = object()


async def _run_manager_case(
    results: list[object],
    *,
    expires_at: object = _DEFAULT_EXPIRY,
    fail_tag: bool = False,
) -> tuple[object, _FakeNotifier, int]:
    from gpt_signup_hybrid.web import manager as manager_mod
    from gpt_signup_hybrid.web import telegram_notifier as notifier_mod

    manager = manager_mod.UpiJobManager()
    manager.set_plus_check_delay(0)
    job = manager_mod.UpiJob(
        id="job1",
        email="a@b.c",
        password="pw",
        secret="sec",
        qr_expires_at=(
            time.time() - 1
            if expires_at is _DEFAULT_EXPIRY
            else expires_at
        ),
    )
    job._tg_worker_msg_id = 123
    job._proxy_knobs = {}
    manager.jobs[job.id] = job
    fake_notifier = _FakeNotifier(fail_tag=fail_tag)
    check_count = 0

    async def fake_check(job_id):
        nonlocal check_count
        item = results[min(check_count, len(results) - 1)]
        check_count += 1
        if isinstance(item, Exception):
            raise item
        return item

    async def fake_resolve(log, *, knobs):
        return "http://new-proxy", "proxy-line"

    old_get = notifier_mod.get_telegram_notifier
    old_resolve = manager_mod._resolve_job_proxy
    notifier_mod.get_telegram_notifier = lambda: fake_notifier
    manager_mod._resolve_job_proxy = fake_resolve
    manager.check_plan = fake_check
    try:
        manager._schedule_plus_check(job)
        task = manager._plus_check_tasks[job.id]
        await task
    finally:
        notifier_mod.get_telegram_notifier = old_get
        manager_mod._resolve_job_proxy = old_resolve
    return manager, fake_notifier, check_count


async def t05_manager_outcomes_and_retry() -> None:
    manager, notifier, checks = await _run_manager_case([
        {"ok": True, "is_plus": True, "source": "live"},
    ])
    assert notifier.tags == [(123, "plus")]
    assert notifier.combos == [("a@b.c", "pw", "sec")]
    assert checks == 1
    assert "job1" not in manager._plus_check_tasks

    _, notifier, checks = await _run_manager_case([
        {"ok": True, "is_plus": False, "source": "live"},
    ])
    assert notifier.tags == [(123, "expired")]
    assert notifier.combos == []
    assert checks == 1

    _, notifier, checks = await _run_manager_case([
        {"ok": False, "is_plus": False},
        {"ok": True, "is_plus": True, "source": "live"},
    ])
    assert notifier.tags == [(123, "plus")]
    assert checks == 2

    _, notifier, checks = await _run_manager_case([
        RuntimeError("network"),
        RuntimeError("network"),
    ])
    assert notifier.tags == [(123, "error")]
    assert checks == 2

    _, notifier, checks = await _run_manager_case([
        {"ok": True, "is_plus": True, "source": "session_fallback"},
        {"ok": True, "is_plus": True, "source": "session_fallback"},
    ])
    assert notifier.tags == [(123, "error")]
    assert notifier.combos == []
    assert checks == 2

    _, notifier, _ = await _run_manager_case(
        [{"ok": True, "is_plus": True, "source": "live"}],
        fail_tag=True,
    )
    assert notifier.tags == []
    assert notifier.combos == [("a@b.c", "pw", "sec")]

    _, notifier, _ = await _run_manager_case(
        [{"ok": True, "is_plus": False, "source": "live"}],
        expires_at=None,
    )
    assert notifier.tags == [(123, "expired")]
    _, notifier, _ = await _run_manager_case(
        [{"ok": True, "is_plus": False, "source": "live"}],
        expires_at=time.time() * 1000,
    )
    assert notifier.tags == [(123, "expired")]


async def t06_manager_identity_and_cancel() -> None:
    from gpt_signup_hybrid.web import manager as manager_mod
    from gpt_signup_hybrid.web import telegram_notifier as notifier_mod

    manager = manager_mod.UpiJobManager()
    manager.set_plus_check_delay(0)
    job = manager_mod.UpiJob(
        id="gone",
        email="a@b.c",
        password="pw",
        qr_expires_at=time.time() - 1,
    )
    job._tg_worker_msg_id = 77
    manager.jobs[job.id] = job
    fake_notifier = _FakeNotifier()

    async def delete_during_check(job_id):
        manager.jobs.pop(job_id, None)
        return {"ok": True, "is_plus": True, "source": "live"}

    old_get = notifier_mod.get_telegram_notifier
    notifier_mod.get_telegram_notifier = lambda: fake_notifier
    manager.check_plan = delete_during_check
    try:
        manager._schedule_plus_check(job)
        await manager._plus_check_tasks[job.id]
        assert fake_notifier.tags == []
        assert fake_notifier.combos == []

        cancel_job = manager_mod.UpiJob(
            id="cancel",
            email="c@d.e",
            password="pw",
            qr_expires_at=time.time() + 60,
        )
        cancel_job._tg_worker_msg_id = 88
        manager.jobs[cancel_job.id] = cancel_job
        manager._schedule_plus_check(cancel_job)
        task = manager._plus_check_tasks[cancel_job.id]
        manager._cancel_plus_check(cancel_job.id)
        await asyncio.sleep(0)
        assert task.cancelled()

        success_job = manager_mod.UpiJob(
            id="success",
            email="s@d.e",
            password="pw",
            status="success",
            qr_expires_at=time.time() + 60,
        )
        error_job = manager_mod.UpiJob(
            id="error",
            email="e@d.e",
            password="pw",
            status="error",
            qr_expires_at=time.time() + 60,
        )
        success_job._tg_worker_msg_id = 91
        error_job._tg_worker_msg_id = 92
        manager.jobs.update({success_job.id: success_job, error_job.id: error_job})
        manager._schedule_plus_check(success_job)
        manager._schedule_plus_check(error_job)
        pending = list(manager._plus_check_tasks.values())
        await manager.stop_all()
        await asyncio.sleep(0)
        assert manager._plus_check_tasks == {}
        assert all(pending_task.cancelled() for pending_task in pending)

        shutdown_job = manager_mod.UpiJob(
            id="shutdown",
            email="x@d.e",
            password="pw",
            status="success",
            qr_expires_at=time.time() + 60,
        )
        shutdown_job._tg_worker_msg_id = 93
        manager.jobs[shutdown_job.id] = shutdown_job
        manager._schedule_plus_check(shutdown_job)
        shutdown_task = manager._plus_check_tasks[shutdown_job.id]
        manager.shutdown()
        await asyncio.sleep(0)
        assert manager._plus_check_tasks == {}
        assert shutdown_task.cancelled()
    finally:
        notifier_mod.get_telegram_notifier = old_get


def t07_manager_config_bounds() -> None:
    from gpt_signup_hybrid.web.manager import UpiJob, UpiJobManager

    manager = UpiJobManager()
    assert manager.plus_check_delay == 60
    manager.set_plus_check_delay(0)
    assert manager.plus_check_delay == 0
    manager.apply_settings({"upi.plus_check_delay": 120})
    assert manager.plus_check_delay == 120
    for value in (-1, 3601):
        _expect_raise(lambda value=value: manager.set_plus_check_delay(value), (ValueError,))
    job = UpiJob(id="hidden", email="a@b.c", password="pw")
    job._tg_worker_msg_id = 123
    assert "_tg_worker_msg_id" not in job.to_dict()


def t08_pydantic_fields() -> None:
    from gpt_signup_hybrid.web.server import (
        SetTelegramConfigRequest,
        SetUpiConfigRequest,
    )

    assert SetTelegramConfigRequest(admin_chat_id="-100123").admin_chat_id == "-100123"
    assert SetUpiConfigRequest(plus_check_delay=120).plus_check_delay == 120
    _expect_raise(lambda: SetUpiConfigRequest(plus_check_delay=-1), (ValidationError,))
    _expect_raise(lambda: SetUpiConfigRequest(plus_check_delay=3601), (ValidationError,))
    _expect_raise(
        lambda: SetTelegramConfigRequest(admin_chat_id="x" * 65),
        (ValidationError,),
    )


async def t09_server_rejects_same_groups() -> None:
    from fastapi import HTTPException
    from gpt_signup_hybrid.web import server
    from gpt_signup_hybrid.web import telegram_notifier as notifier_mod

    class FakeNotifier:
        configured = True

        def set_credentials(self, *args):
            raise AssertionError("must reject before mutating notifier")

    class FakeRepo:
        def bulk_set(self, values):
            raise AssertionError("must reject before persist")

    old_get = notifier_mod.get_telegram_notifier
    old_repo = server._get_settings_repo
    notifier_mod.get_telegram_notifier = lambda: FakeNotifier()
    server._get_settings_repo = lambda: FakeRepo()
    try:
        payload = server.SetTelegramConfigRequest(
            bot_token="123:ABC",
            chat_id="-100same",
            admin_chat_id="-100same",
        )
        try:
            await server.set_telegram_config(payload)
        except HTTPException as exc:
            assert exc.status_code == 400
        else:
            raise AssertionError("expected HTTPException(400)")
    finally:
        notifier_mod.get_telegram_notifier = old_get
        server._get_settings_repo = old_repo


async def t10_server_preserves_admin_and_persists_first() -> None:
    from fastapi import HTTPException
    from gpt_signup_hybrid.web import server
    from gpt_signup_hybrid.web import telegram_notifier as notifier_mod

    class FakeNotifier:
        configured = False
        admin_chat_id = "-100admin"

        def __init__(self) -> None:
            self.calls: list[tuple[object, ...]] = []

        def set_credentials(self, *args):
            self.calls.append(args)
            self.configured = bool(args[0] and args[1])

    class FakeRepo:
        def __init__(self) -> None:
            self.values = {"telegram.admin_chat_id": "-100admin"}

        def get(self, key):
            return self.values.get(key)

        def bulk_set(self, values):
            self.values.update(values)

    class FailingRepo(FakeRepo):
        def bulk_set(self, values):
            raise RuntimeError("db down")

    old_get = notifier_mod.get_telegram_notifier
    old_repo = server._get_settings_repo
    try:
        notifier = FakeNotifier()
        repo = FakeRepo()
        notifier_mod.get_telegram_notifier = lambda: notifier
        server._get_settings_repo = lambda: repo
        payload = server.SetTelegramConfigRequest(
            bot_token="123:ABC",
            chat_id="-100worker",
        )
        await server.set_telegram_config(payload)
        assert repo.values["telegram.admin_chat_id"] == "-100admin"
        # Multi-group: server truyền worker_chat_ids list (chat_id legacy → [chat_id]).
        assert notifier.calls == [("123:ABC", ["-100worker"], "-100admin")]

        failing_notifier = FakeNotifier()
        failing_repo = FailingRepo()
        notifier_mod.get_telegram_notifier = lambda: failing_notifier
        server._get_settings_repo = lambda: failing_repo
        payload = server.SetTelegramConfigRequest(
            bot_token="456:DEF",
            chat_id="-100worker2",
        )
        try:
            await server.set_telegram_config(payload)
        except HTTPException as exc:
            assert exc.status_code == 500
        else:
            raise AssertionError("expected HTTPException(500)")
        assert failing_notifier.calls == []
    finally:
        notifier_mod.get_telegram_notifier = old_get
        server._get_settings_repo = old_repo


def t11_lifecycle_cancel_wiring() -> None:
    from gpt_signup_hybrid.web.manager import UpiJobManager

    for method_name in ("retry_job", "remove_job", "clear_finished"):
        source = inspect.getsource(getattr(UpiJobManager, method_name))
        assert "_cancel_plus_check" in source, method_name
    for method_name in ("stop_all", "shutdown"):
        source = inspect.getsource(getattr(UpiJobManager, method_name))
        assert "_cancel_all_plus_checks" in source, method_name
    from gpt_signup_hybrid.web import server
    source = inspect.getsource(server.notify_upi_job)
    assert "previous_enabled" in source
    assert "finally" in source
    assert 'job.status != "success"' not in source


async def t12_plus_check_timeout() -> None:
    from gpt_signup_hybrid.web import manager as manager_mod
    from gpt_signup_hybrid.web import telegram_notifier as notifier_mod

    manager = manager_mod.UpiJobManager()
    manager.set_plus_check_delay(0)
    job = manager_mod.UpiJob(
        id="timeout",
        email="t@d.e",
        password="pw",
        qr_expires_at=time.time() - 1,
    )
    job._tg_worker_msg_id = 94
    manager.jobs[job.id] = job
    fake_notifier = _FakeNotifier()

    async def slow_check(job_id):
        await asyncio.sleep(0.1)
        return {"ok": True, "is_plus": True, "source": "live"}

    async def fake_resolve(log, *, knobs):
        return "http://new-proxy", "proxy-line"

    old_timeout = manager_mod._PLUS_CHECK_TIMEOUT
    old_resolve = manager_mod._resolve_job_proxy
    old_get = notifier_mod.get_telegram_notifier
    manager_mod._PLUS_CHECK_TIMEOUT = 0.01
    manager_mod._resolve_job_proxy = fake_resolve
    notifier_mod.get_telegram_notifier = lambda: fake_notifier
    manager.check_plan = slow_check
    try:
        manager._schedule_plus_check(job)
        await manager._plus_check_tasks[job.id]
        assert fake_notifier.tags == [(94, "error")]
        assert fake_notifier.combos == []
    finally:
        manager_mod._PLUS_CHECK_TIMEOUT = old_timeout
        manager_mod._resolve_job_proxy = old_resolve
        notifier_mod.get_telegram_notifier = old_get


async def t13_manual_notify_accepts_any_job_with_qr() -> None:
    from gpt_signup_hybrid.web import server
    from gpt_signup_hybrid.web import telegram_notifier as notifier_mod

    qr_path = Path(tempfile.mkdtemp()) / "qr.png"
    qr_path.write_bytes(b"fake-qr")

    class FakeManager:
        def __init__(self) -> None:
            self.jobs = {
                "err": types.SimpleNamespace(
                    status="error",
                    qr_path=str(qr_path),
                    email="err@example.com",
                    qr_expires_at=1781622292,
                )
            }

    class FakeNotifier:
        configured = True

        def __init__(self) -> None:
            self.enabled = False
            self.calls: list[dict[str, object]] = []

        def set_enabled(self, enabled):
            self.enabled = bool(enabled)

        async def notify_upi_qr(self, **kwargs):
            assert self.enabled is True
            self.calls.append(kwargs)
            return 123

    fake_notifier = FakeNotifier()
    old_manager = server.get_upi_manager
    old_get = notifier_mod.get_telegram_notifier
    server.get_upi_manager = FakeManager
    notifier_mod.get_telegram_notifier = lambda: fake_notifier
    try:
        response = await server.notify_upi_job("err")
        assert response.status_code == 200
        assert fake_notifier.enabled is False
        assert fake_notifier.calls == [{
            "email": "err@example.com",
            "qr_path": str(qr_path),
            "qr_expires_at": 1781622292,
        }]
    finally:
        server.get_upi_manager = old_manager
        notifier_mod.get_telegram_notifier = old_get


def main() -> int:
    tests = [
        ("01 settings keys + validators", t01_settings_keys_and_types, False),
        ("02 existing QR expiry helper", t02_existing_qr_helpers, False),
        ("03 notifier routing + formats", t03_notifier_routes_and_formats, True),
        ("04 notifier skip returns None", t04_notifier_skip_contract, True),
        ("05 manager outcomes + retry", t05_manager_outcomes_and_retry, True),
        ("06 manager identity + cancel", t06_manager_identity_and_cancel, True),
        ("07 manager delay config", t07_manager_config_bounds, False),
        ("08 Pydantic config fields", t08_pydantic_fields, False),
        ("09 reject same worker/admin", t09_server_rejects_same_groups, True),
        ("10 preserve admin + persist first", t10_server_preserves_admin_and_persists_first, True),
        ("11 lifecycle cancel wiring", t11_lifecycle_cancel_wiring, False),
        ("12 Plus-check timeout → error", t12_plus_check_timeout, True),
        ("13 manual notify accepts any job with QR", t13_manual_notify_accepts_any_job_with_qr, True),
    ]
    for label, fn, is_async in tests:
        (_check_async if is_async else _check)(label, fn)
    print(f"\n=== RESULT: {PASSED} passed, {FAILED} failed ===", flush=True)
    return 0 if FAILED == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
