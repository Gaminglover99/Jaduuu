"""Syntax + invariants check cho get_session_pure_request sau fix HTTP 409.

Fix: bỏ fallback authorize/continue (nguồn của 409 invalid_state), đổi sentinel
flow "login" → "password_verify" theo reference chatgpt-checkout-replay.py.

Chạy: python3 test/check_session_phase_syntax.py
"""
from __future__ import annotations

import ast
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TARGET = ROOT / "session_phase.py"


def main() -> int:
    if not TARGET.exists():
        print(f"[FAIL] file not found: {TARGET}", flush=True)
        return 1

    src = TARGET.read_text(encoding="utf-8")
    try:
        tree = ast.parse(src, filename=str(TARGET))
    except SyntaxError as exc:
        print(f"[FAIL] syntax error: {exc}", flush=True)
        return 1
    print(f"[PASS] AST parse — {TARGET.name}", flush=True)

    found_pure = False
    found_helper = False
    found_detect = False
    for node in ast.walk(tree):
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "get_session_pure_request":
            found_pure = True
            for sub in ast.walk(node):
                if isinstance(sub, ast.FunctionDef):
                    if sub.name == "_do_bootstrap":
                        found_helper = True
                    elif sub.name == "_detect_flow_from_landing":
                        found_detect = True

    for ok, name in (
        (found_pure, "get_session_pure_request"),
        (found_helper, "_do_bootstrap"),
        (found_detect, "_detect_flow_from_landing"),
    ):
        if not ok:
            print(f"[FAIL] {name} không tìm thấy", flush=True)
            return 1
        print(f"[PASS] {name} defined", flush=True)

    # ── Invariants MỚI (after fix) ──
    must_have = [
        ('"password_verify"', "sentinel flow = password_verify cho password/verify"),
        ("/mfa-challenge", "_detect_flow_from_landing nhận diện /mfa-challenge"),
        ("/login-enroll-passkey", "_detect_flow_from_landing nhận diện /login-enroll-passkey"),
        ("assume password flow", "fallback assume password thay cho authorize/continue"),
    ]
    for snippet, label in must_have:
        if snippet not in src:
            print(f"[FAIL] thiếu invariant {label!r} (cần chuỗi {snippet!r})", flush=True)
            return 1
        print(f"[PASS] invariant: {label}", flush=True)

    # ── Invariants ĐÃ XOÁ (không được tồn tại nữa) ──
    must_not_have = [
        ("_step_authorize_continue", "authorize/continue call (nguồn của HTTP 409)"),
        ('_get_sentinel_token(session, device_id, "login"', 'sentinel flow="login" trước password verify'),
        ("re-bootstrap KHÔNG login_hint", "fallback path cũ gây 409"),
    ]
    for snippet, label in must_not_have:
        if snippet in src:
            print(f"[FAIL] vẫn còn invariant cũ {label!r} (chuỗi {snippet!r}) — chưa xoá fallback gây 409", flush=True)
            return 1
        print(f"[PASS] đã xoá: {label}", flush=True)

    print("[PASS] all checks ok", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
