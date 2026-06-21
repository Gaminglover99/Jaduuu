"""Phase 6 — integration harness mô phỏng all-blocked → outer-loop retry.

Chạy:
    .venv/bin/python test/check_upi_relogin_cycle_e2e.py

Patch tại SOURCE module (lazy-import trong _run_one_cycle) + module-level
(web.upi_runner). Call-counter assert TRƯỚC logic (RT C5 — bắt patch sai scope).
Deterministic, không network. Cover brainstorm §8: regression(=1), retry(=2),
happy, mixed-no-retry, retry-same-proxy (Q3), mask(C2), proxy_used(C3),
budget-guard(Q1).
"""
from __future__ import annotations

import asyncio
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT.parent))

import gpt_signup_hybrid.web.upi_runner as runner  # noqa: E402
import gpt_signup_hybrid.session_phase as session_phase  # noqa: E402
import gpt_signup_hybrid.pay_upi_http as pay_upi_http  # noqa: E402
import gpt_signup_hybrid.random_profile as random_profile  # noqa: E402
import gpt_signup_hybrid.stripe_token as stripe_token  # noqa: E402
import curl_cffi.requests as ccr  # noqa: E402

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


class _FakeSession:
    def __init__(self, *a, **k):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


class _Counters:
    def __init__(self):
        self.login = 0
        self.acquire = 0


def _install_patches(*, approve_behavior, login_sleep=0.0,
                      confirm_behavior=None, login_fail_on=None):
    """Cài fake + trả (counters, restore_fn).

    approve_behavior: callable(attempt_index:int) -> dict approve result.
    confirm_behavior: callable(cycle_login_count:int) -> dict confirm result
        (None = ok rỗng). Dùng phân biệt QR data theo cycle (H1).
    login_fail_on: cycle index (theo counters.login) raise SessionError (H2).
    """
    counters = _Counters()
    saved: list[tuple[object, str, object]] = []

    def _set(mod, name, val):
        saved.append((mod, name, getattr(mod, name)))
        setattr(mod, name, val)

    async def fake_get_session(**kw):
        counters.login += 1
        if login_sleep:
            await asyncio.sleep(login_sleep)
        if login_fail_on is not None and counters.login == login_fail_on:
            # Non-retryable → cycle login fail ngay (không retry 3 lần).
            raise session_phase.SessionError("password verify failed")
        return {"accessToken": f"tok-c{counters.login}",
                "user": {"email": "x@x"}, "__cookies": [{"name": f"c{counters.login}"}]}

    async def fake_stripe_init(*a, **k):
        return {"id": "pp_fake"}  # _extract_amount → 0 (tránh no-free-offer)

    def fake_profile(*a, **k):
        return {"name": "fake"}

    async def fake_extract_config(*a, **k):
        raise stripe_token.StripeTokenExtractError("skip in test")

    async def fake_checkout(*a, **k):
        return {
            "checkout_session_id": "cs_live_fake",
            "publishable_key": "pk_fake",
            "checkout_ui_mode": "custom",
        }

    async def fake_elements(*a, **k):
        return {"session_id": "es_fake"}

    async def fake_confirm(*a, **k):
        # Real _stripe_confirm_upi_qr trả attempt có "variant"; mirror để matches
        # aggregation (source=f"confirm:{variant}") không KeyError.
        base = (confirm_behavior(counters.login) if confirm_behavior is not None
                else {"ok": True, "http_status": 200, "data": None})
        base.setdefault("variant", k.get("variant"))
        return base

    async def fake_refresh(*a, **k):
        return {"ok": True, "http_status": 200, "proxy": "-"}

    async def fake_download(*a, **k):
        return {"rendered": False, "reason": "no qr in test"}

    _approve_idx = {"n": 0}

    async def fake_approve(*a, **k):
        _approve_idx["n"] += 1
        return approve_behavior(_approve_idx["n"])

    # SOURCE module (lazy-import trong _run_one_cycle).
    _set(session_phase, "get_session_pure_request", fake_get_session)
    _set(pay_upi_http, "_stripe_init", fake_stripe_init)
    _set(random_profile, "random_india_profile", fake_profile)
    _set(stripe_token, "extract_config_live", fake_extract_config)
    _set(ccr, "AsyncSession", _FakeSession)
    # Module-level trên web.upi_runner.
    _set(runner, "_create_chatgpt_checkout", fake_checkout)
    _set(runner, "_stripe_elements_session", fake_elements)
    _set(runner, "_stripe_confirm_upi_qr", fake_confirm)
    _set(runner, "_stripe_payment_page_refresh_retry", fake_refresh)
    _set(runner, "_download_qr_image", fake_download)
    _set(runner, "_chatgpt_approve_checkout", fake_approve)
    # Tắt delay/cooldown (khỏi chờ thật trong test).
    _set(runner, "INTER_CYCLE_COOLDOWN", 0.0)
    _set(runner, "APPROVE_DELAY", 0.0)

    def restore():
        for mod, name, val in reversed(saved):
            setattr(mod, name, val)

    return counters, restore


def _run(*, approve_behavior, max_cycles, acquire=None, job_timeout=1800,
         login_sleep=0.0, capture_logs=None, confirm_behavior=None,
         login_fail_on=None):
    counters, restore = _install_patches(
        approve_behavior=approve_behavior, login_sleep=login_sleep,
        confirm_behavior=confirm_behavior, login_fail_on=login_fail_on)
    qr_out = Path(tempfile.mkdtemp()) / "qr.png"
    logs: list[str] = [] if capture_logs is None else capture_logs

    async def _go():
        return await runner.run_upi_qr_probe(
            email="user@x.com", password="pw", secret=None,
            proxy_pool=[], login_proxy="http://u:p@1.2.3.4:8080",
            approve_retries=2, qr_out_path=qr_out, log=logs.append,
            max_outer_cycles=max_cycles, acquire_login_proxy=acquire,
            job_timeout=job_timeout,
        )

    try:
        result = asyncio.run(_go())
    finally:
        restore()
    return result, counters, logs


# ── behaviors ────────────────────────────────────────────────────────────
def _always_blocked(_n):
    return {"ok": False, "result": "blocked", "http_status": 200}


def _always_approved(_n):
    return {"ok": True, "result": "approved", "http_status": 200, "data": {}}


def _mixed(n):
    # attempt 1 blocked, attempt 2 exception (result không phải blocked).
    return ({"ok": False, "result": "blocked", "http_status": 200} if n == 1
            else {"ok": False, "result": "exception", "http_status": 200})


def _blocked_or_403(n):
    # Case thực tế: xen kẽ blocked (200) + 403 (IP edge block) → vẫn retry.
    return ({"ok": False, "result": "blocked", "http_status": 200} if n % 2
            else {"ok": False, "result": None, "http_status": 403})


# ── scenarios ────────────────────────────────────────────────────────────
def t01_retry_all_blocked():
    calls = {"n": 0}

    async def cb():
        calls["n"] += 1
        return (f"http://a:b@9.9.9.{calls['n']}:8080", "line")

    result, counters, _ = _run(
        approve_behavior=_always_blocked, max_cycles=2, acquire=cb)
    assert counters.login > 0, "RT C5 — login counter=0 (patch sai scope)"
    assert result.cycle_count == 2, f"cycle_count={result.cycle_count}"
    assert counters.login == 2, f"login={counters.login}"
    assert calls["n"] == 1, f"acquire={calls['n']} (chỉ cycle 2)"
    assert "cycles=2" in (result.error or ""), result.error
    assert result.ok is False


def t02_regression_single_cycle():
    result, counters, _ = _run(approve_behavior=_always_blocked, max_cycles=1)
    assert result.cycle_count == 1
    assert counters.login == 1
    assert "cycles=" not in (result.error or ""), result.error


def t03_happy_no_retry():
    result, counters, _ = _run(approve_behavior=_always_approved, max_cycles=2)
    assert counters.login == 1, f"login={counters.login}"
    assert result.cycle_count == 1
    # approved nhưng QR không render (fake) → ok phụ thuộc qr; chỉ assert không retry.


def t04_mixed_no_retry():
    result, counters, _ = _run(approve_behavior=_mixed, max_cycles=2)
    assert result.cycle_count == 1, f"cycle_count={result.cycle_count}"
    assert counters.login == 1


def t05_retry_same_proxy_q3():
    # acquire=None (login_via_proxy off) → vẫn retry với billing+token mới.
    result, counters, _ = _run(
        approve_behavior=_always_blocked, max_cycles=2, acquire=None)
    assert result.cycle_count == 2, f"cycle_count={result.cycle_count}"
    assert counters.login == 2


def t06_mask_no_creds_leak_c2():
    calls = {"n": 0}

    async def cb():
        calls["n"] += 1
        return ("http://secretu:secretp@5.6.7.8:8080", "line")

    _result, _counters, logs = _run(
        approve_behavior=_always_blocked, max_cycles=2, acquire=cb)
    joined = "\n".join(logs)
    assert "secretu:secretp@5.6.7.8" not in joined, "RT C2 — creds leak vào log"


def t07_proxy_used_last_cycle_c3():
    calls = {"n": 0}

    async def cb():
        calls["n"] += 1
        return (f"http://a:b@7.7.7.{calls['n']}:8080", "line")

    result, _counters, _ = _run(
        approve_behavior=_always_blocked, max_cycles=2, acquire=cb)
    # proxy_used = proxy cycle cuối (cycle 2 = ...7.7.7.1), KHÔNG phải login_proxy cycle-1.
    assert result.proxy_used == "http://a:b@7.7.7.1:8080", result.proxy_used


def t08_budget_guard_q1():
    # login chậm → sau cycle 1 hết budget → cycle 2 skip → cycle_count==1.
    result, counters, _ = _run(
        approve_behavior=_always_blocked, max_cycles=2, acquire=None,
        job_timeout=0.1, login_sleep=0.1)
    assert result.cycle_count == 1, f"cycle_count={result.cycle_count}"
    assert counters.login == 1, f"login={counters.login}"


def _confirm_qr_per_cycle(login_count):
    # QR image URL khác nhau theo cycle (login_count = số cycle đã login).
    return {
        "ok": True, "http_status": 200,
        "data": {"qr_code_url": f"https://stripe.com/qr_cycle{login_count}.png"},
    }


def t09_qr_scoped_to_current_cycle_h1():
    # H1 — cycle 1 confirm có QR; all-blocked → cycle 2 confirm QR khác. QR cuối
    # PHẢI là của cycle 2 (không bắt nhầm QR cycle-1 đã chết từ list dùng chung).
    result, _counters, _ = _run(
        approve_behavior=_always_blocked, max_cycles=2, acquire=None,
        confirm_behavior=_confirm_qr_per_cycle)
    assert result.cycle_count == 2, f"cycle_count={result.cycle_count}"
    assert result.qr_source_url and result.qr_source_url.endswith("qr_cycle2.png"), \
        f"qr stale: {result.qr_source_url}"


def t11_retry_blocked_or_403():
    # 403 (IP edge block) lẫn blocked → vẫn all-reject → retry cycle 2.
    result, counters, _ = _run(
        approve_behavior=_blocked_or_403, max_cycles=2, acquire=None)
    assert result.cycle_count == 2, f"cycle_count={result.cycle_count}"
    assert counters.login == 2, f"login={counters.login}"


def t10_cycle2_login_fail_h2():
    # H2 — cycle 1 all-blocked (token tok-c1), cycle 2 login fail. Phải: error là
    # login fail (KHÔNG "confirm thất bại"); token cycle-1 vẫn export (last-good).
    result, counters, _ = _run(
        approve_behavior=_always_blocked, max_cycles=2, acquire=None,
        login_fail_on=2)
    assert result.cycle_count == 2, f"cycle_count={result.cycle_count}"
    assert counters.login == 2, f"login={counters.login}"
    assert "confirm thất bại" not in (result.error or ""), result.error
    assert "login fail" in (result.error or "").lower() or "warning_banner" in (result.error or "").lower(), result.error
    # Token cycle-1 (login OK gần nhất) vẫn giữ để export — KHÔNG mất.
    assert result.access_token == "tok-c1", f"token lost/wrong: {result.access_token}"


def main() -> int:
    tests = [
        ("01 all-blocked → retry cycle 2 (§8.5)", t01_retry_all_blocked),
        ("02 regression max_cycles=1 (§8.7)", t02_regression_single_cycle),
        ("03 happy approved → no retry (§8.3)", t03_happy_no_retry),
        ("04 mixed exception → no retry (§8.4)", t04_mixed_no_retry),
        ("05 retry-same-proxy Q3 (đảo RT C10)", t05_retry_same_proxy_q3),
        ("06 mask creds cycle-2 (RT C2)", t06_mask_no_creds_leak_c2),
        ("07 proxy_used = cycle cuối (RT C3)", t07_proxy_used_last_cycle_c3),
        ("08 budget-guard skip cycle 2 (Q1)", t08_budget_guard_q1),
        ("09 QR scoped to current cycle (H1)", t09_qr_scoped_to_current_cycle_h1),
        ("10 cycle-2 login fail keeps token (H2)", t10_cycle2_login_fail_h2),
        ("11 retry khi blocked+403 (IP edge)", t11_retry_blocked_or_403),
    ]
    for label, fn in tests:
        _check(label, fn)
    print(f"\n--- summary: {PASSED} pass, {FAILED} fail ---", flush=True)
    return 0 if FAILED == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
