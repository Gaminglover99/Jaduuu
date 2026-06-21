"""Behavioral test: get_session_pure_request KHÔNG còn gọi authorize/continue.

Trước fix: khi landing URL không khớp /log-in/password hay /email-verification,
code rơi vào fallback re-bootstrap → _step_authorize_continue → HTTP 409
invalid_state. Sau fix: assume password flow + thử /api/accounts/password/verify
trực tiếp; không có call nào tới /api/accounts/authorize/continue.

Test mock HTTP session, capture mọi request, assert:
  1. KHÔNG có POST /api/accounts/authorize/continue
  2. CÓ POST /api/accounts/password/verify
  3. Sentinel call cuối (cho password verify) dùng flow="password_verify"

Chạy: python3 test/check_session_phase_no_authorize_continue.py
"""
from __future__ import annotations

import asyncio
import sys
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT.parent))


class _Resp:
    def __init__(self, status_code=200, json_data=None, text="", headers=None, url=""):
        self.status_code = status_code
        self._json = json_data or {}
        self.text = text
        self.headers = headers or {}
        self.url = url
        self.cookies = {}

    def json(self):
        return self._json

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class _CookieJar:
    def __init__(self):
        self._d = {}
        self.jar = []

    def get(self, name, default=None):
        return self._d.get(name, default)

    def set(self, name, value, **_):
        self._d[name] = value


class _FakeSession:
    def __init__(self, *_, **__):
        self.cookies = _CookieJar()
        # __Secure-next-auth.session-token cookie set sau callback consume.
        self.requests: list[tuple[str, str]] = []  # (method, url)

    def close(self):
        pass

    # ── http methods ─────────────────────────────────────────────────
    def get(self, url, **kw):
        self.requests.append(("GET", url))
        # GET authorize trả về landing URL "lạ" (KHÔNG /log-in/password)
        # để trigger fallback branch — đây là kịch bản tái hiện HTTP 409.
        if "auth.openai.com/authorize" in url:
            return _Resp(
                200,
                text="<html></html>",
                url="https://auth.openai.com/log-in",  # landing lạ
            )
        if "/api/auth/session" in url:
            # Trả accessToken để flow kết thúc OK.
            return _Resp(
                200,
                json_data={
                    "accessToken": "fake-access-token",
                    "user": {"email": "test@outlook.com"},
                    "expires": "2099-01-01",
                },
            )
        return _Resp(200, json_data={}, url=url)

    def post(self, url, **kw):
        self.requests.append(("POST", url))
        # CSRF
        if url.endswith("/api/auth/csrf"):
            return _Resp(200, json_data={"csrfToken": "fake-csrf"})
        # signin/openai
        if "/api/auth/signin/openai" in url:
            return _Resp(
                200,
                json_data={"url": "https://auth.openai.com/authorize?fake=1"},
            )
        # password verify → 200 OK với MFA continue
        if url.endswith("/api/accounts/password/verify"):
            return _Resp(
                200,
                json_data={
                    "page": {"type": "mfa_challenge"},
                    "continue_url": "https://auth.openai.com/mfa-challenge/abc123",
                },
            )
        if url.endswith("/api/accounts/mfa/verify"):
            return _Resp(
                200,
                json_data={
                    "continue_url": (
                        "https://chatgpt.com/api/auth/callback/openai?code=fake"
                    ),
                },
            )
        if url.endswith("/api/accounts/mfa/issue_challenge"):
            return _Resp(200, json_data={"ok": True})
        # authorize/continue — KHÔNG được gọi nữa. Nếu gọi thì giả 409.
        if "/api/accounts/authorize/continue" in url:
            return _Resp(
                409,
                text='{"error":{"code":"invalid_state"}}',
                json_data={"error": {"code": "invalid_state"}},
            )
        return _Resp(200, json_data={})


def _install_patches(fake_sess: _FakeSession, sentinel_calls: list[str]):
    """Patch các symbol mà get_session_pure_request import từ request_phase."""
    from gpt_signup_hybrid import request_phase

    request_phase._create_session = lambda **kw: fake_sess
    request_phase._step_csrf = lambda sess, log: "fake-csrf"
    request_phase._step_auth_url = lambda sess, csrf, log, **kw: (
        "https://auth.openai.com/authorize?fake=1"
    )

    def _record_sentinel(sess, did, flow, log, **kw):
        sentinel_calls.append(flow)
        return "fake-sentinel-token"

    request_phase._get_sentinel_token = _record_sentinel
    request_phase._common_headers = lambda referer="": {"Referer": referer}
    request_phase._step_follow_redirects = lambda sess, url, log: (
        "https://chatgpt.com/api/auth/callback/openai?code=fake",
        "https://chatgpt.com/",
    )

    def _fake_consume_callback(sess, url, log):
        # Set NextAuth session-token cookie để _has_session_cookie() pass.
        sess.cookies.set("__Secure-next-auth.session-token", "fake-cookie")
        return True

    request_phase._consume_callback = _fake_consume_callback
    request_phase._get_session_tokens = lambda sess, log: {}
    request_phase._step_resend_otp = lambda *a, **kw: None
    request_phase._step_verify_otp = lambda *a, **kw: {}
    request_phase._is_tls_error = lambda exc: False
    request_phase._IMPERSONATE_CANDIDATES = ["chrome145"]
    request_phase.USER_AGENT = "fake-ua"

    # totp_helper.generate_code
    from gpt_signup_hybrid import totp_helper
    totp_helper.generate_code = lambda secret: "123456"


async def _run() -> int:
    fake_sess = _FakeSession()
    sentinel_calls: list[str] = []
    _install_patches(fake_sess, sentinel_calls)

    from gpt_signup_hybrid.session_phase import get_session_pure_request

    logs: list[str] = []

    def _log(msg):
        logs.append(str(msg))

    try:
        result = await get_session_pure_request(
            email="test@outlook.com",
            password="fakepass",
            secret="JBSWY3DPEHPK3PXP",
            proxy=None,
            mail_provider=None,
            log=_log,
        )
    except Exception as exc:
        print(f"[FAIL] get_session_pure_request raised: {type(exc).__name__}: {exc}", flush=True)
        for ln in logs[-15:]:
            print(f"   log: {ln}")
        return 1

    # ── Assertion 1: KHÔNG call authorize/continue ──
    bad = [r for r in fake_sess.requests if "/api/accounts/authorize/continue" in r[1]]
    if bad:
        print(f"[FAIL] vẫn còn call authorize/continue (bug HTTP 409): {bad}", flush=True)
        return 1
    print("[PASS] KHÔNG call /api/accounts/authorize/continue", flush=True)

    # ── Assertion 2: CÓ call password/verify ──
    pw = [r for r in fake_sess.requests if r[1].endswith("/password/verify")]
    if not pw:
        print(f"[FAIL] không có call /api/accounts/password/verify", flush=True)
        print(f"   requests: {fake_sess.requests}")
        return 1
    print(f"[PASS] có call password/verify ({len(pw)} lần)", flush=True)

    # ── Assertion 3: sentinel flow="password_verify" được dùng ──
    if "password_verify" not in sentinel_calls:
        print(
            f"[FAIL] sentinel KHÔNG dùng flow=password_verify; got: {sentinel_calls}",
            flush=True,
        )
        return 1
    print(f"[PASS] sentinel flows: {sentinel_calls}", flush=True)

    # ── Assertion 4: result có accessToken ──
    if not isinstance(result, dict) or not result.get("accessToken"):
        print(f"[FAIL] result không có accessToken: {result}", flush=True)
        return 1
    print(f"[PASS] accessToken: {result['accessToken'][:20]}...", flush=True)

    print("[PASS] all behavioral checks ok", flush=True)
    return 0


def main() -> int:
    return asyncio.run(_run())


if __name__ == "__main__":
    sys.exit(main())
