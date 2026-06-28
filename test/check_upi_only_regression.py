"""Regression contracts that must survive the UPI-only strip.

Run:
    python3 test/check_upi_only_regression.py
"""
from __future__ import annotations

import asyncio
import inspect
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT.parent))


def _check_upi_job_contract() -> None:
    from gpt_signup_hybrid.web.manager import UpiJob, UpiJobManager

    job = UpiJob(
        id="contract-job",
        email="user@example.com",
        password="plain-password",
        secret="JBSWY3DPEHPK3PXP",
    )
    public = job.to_dict()
    full = job.to_dict_full()

    for payload in (public, full):
        assert "password" not in payload
        assert "secret" not in payload
        assert "plain-password" not in repr(payload)
        assert "JBSWY3DPEHPK3PXP" not in repr(payload)

    async def check_settings() -> None:
        manager = UpiJobManager(max_concurrent=1)
        manager.set_max_concurrent(50)
        manager.set_job_timeout(7200)
        manager.set_approve_retries(2000)
        manager.set_max_outer_cycles(5)
        assert manager.max_concurrent == 50
        assert manager.job_timeout == 7200
        assert manager.approve_retries == 2000
        assert manager.max_outer_cycles == 5
        await manager.shutdown()

    asyncio.run(check_settings())


def _check_pure_http_login_contract() -> None:
    from gpt_signup_hybrid import pay_upi_http, session_phase
    from gpt_signup_hybrid.web.upi_runner import run_upi_qr_probe

    login = session_phase.get_session_pure_request
    assert asyncio.iscoroutinefunction(login)
    assert pay_upi_http.get_session_pure_request is login
    assert list(inspect.signature(login).parameters) == [
        "email",
        "password",
        "secret",
        "proxy",
        "mail_provider",
        "log",
    ]
    assert list(inspect.signature(run_upi_qr_probe).parameters) == [
        "email",
        "password",
        "secret",
        "proxy_pool",
        "approve_retries",
        "qr_out_path",
        "log",
        "login_proxy",
        "max_outer_cycles",
        "acquire_login_proxy",
        "job_timeout",
        "db_path",
    ]


def _check_upi_route_contract() -> None:
    from gpt_signup_hybrid.web.server import app

    actual = {
        (method, route.path)
        for route in app.routes
        for method in getattr(route, "methods", set())
        if route.path.startswith("/api/upi/")
    }
    expected = {
        ("GET", "/api/upi/jobs"),
        ("GET", "/api/upi/export"),
        ("GET", "/api/upi/jobs/{job_id}"),
        ("GET", "/api/upi/jobs/{job_id}/log"),
        ("GET", "/api/upi/jobs/{job_id}/qr"),
        ("POST", "/api/upi/jobs"),
        ("POST", "/api/upi/jobs/{job_id}/retry"),
        ("POST", "/api/upi/jobs/{job_id}/check-session"),
        ("DELETE", "/api/upi/jobs/{job_id}"),
        ("POST", "/api/upi/jobs/stop-all"),
        ("POST", "/api/upi/jobs/clear-finished"),
        ("GET", "/api/upi/config"),
        ("POST", "/api/upi/config"),
        ("POST", "/api/upi/jobs/{job_id}/notify"),
    }
    assert actual == expected, (actual - expected, expected - actual)


def main() -> int:
    _check_upi_job_contract()
    _check_pure_http_login_contract()
    _check_upi_route_contract()
    print("[PASS] UPI regression contracts", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
