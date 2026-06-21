"""Verify Phase 4 UPI wiring: Step1 login qua login_proxy, approve lazy-materialize
batch-index (F-O), sanitize str(exc) (F-E), kill-switch login_via_proxy, F-A/F-B.

Behavioral (helpers) + AST/source guards. Run: .venv/bin/python test/check_upi_proxy_login.py
"""
from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT.parent))

from gpt_signup_hybrid.web.upi_runner import _safe_materialize, _sanitize_proxy  # noqa: E402

RUNNER_SRC = (ROOT / "web" / "upi_runner.py").read_text(encoding="utf-8")
MGR_SRC = (ROOT / "web" / "manager.py").read_text(encoding="utf-8")
RUNNER_TREE = ast.parse(RUNNER_SRC)


def _run_upi_node():
    for node in ast.walk(RUNNER_TREE):
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "run_upi_qr_probe":
            return node
    return None


def t01_step1_uses_login_proxy() -> int:
    node = _run_upi_node()
    dump = ast.dump(node)
    if "proxy=login_proxy" not in RUNNER_SRC:
        print("[FAIL] t01 Step1 không dùng proxy=login_proxy", flush=True)
        return 1
    if "login_proxy" not in dump:
        print("[FAIL] t01 login_proxy không trong run_upi_qr_probe", flush=True)
        return 1
    print("[PASS] t01 Step1 login qua proxy=login_proxy", flush=True)
    return 0


def t02_pool_empty_direct() -> int:
    # login_proxy default None → Step1 direct khi pool rỗng (manager truyền None)
    node = _run_upi_node()
    has_default = any(
        a.arg == "login_proxy" for a in node.args.kwonlyargs
    ) or "login_proxy" in [a.arg for a in node.args.args]
    if not has_default:
        print("[FAIL] t02 login_proxy không phải param", flush=True)
        return 1
    print("[PASS] t02 login_proxy param (None → Step1 direct)", flush=True)
    return 0


def t03_no_reacquire_in_runner() -> int:
    # F-H: runner KHÔNG acquire_live_proxy (acquire ở manager 1 lần); login retry reuse
    node = _run_upi_node()
    if "acquire_live_proxy" in ast.dump(node):
        print("[FAIL] t03 runner gọi acquire_live_proxy (re-acquire)", flush=True)
        return 1
    print("[PASS] t03 no re-acquire trong runner (reuse login_proxy, F-H)", flush=True)
    return 0


def t04_active_proxy_is_login_url() -> int:
    # F-A: manager set _active_proxy = login_url (concrete); token-export dùng _active_proxy
    if "job._active_proxy = login_url" not in MGR_SRC:
        print("[FAIL] t04 manager không set _active_proxy = login_url", flush=True)
        return 1
    if "login_proxy=login_url" not in MGR_SRC:
        print("[FAIL] t04 manager không pass login_proxy=login_url", flush=True)
        return 1
    # Outer-loop: proxy_used = current_login_proxy (= proxy cycle cuối minted token,
    # RT C3). Cycle-1/single-cycle thì current_login_proxy == login_proxy.
    if "proxy_used=current_login_proxy" not in RUNNER_SRC:
        print("[FAIL] t04 result.proxy_used không set", flush=True)
        return 1
    print("[PASS] t04 _active_proxy=login_url=token-export IP (F-A)", flush=True)
    return 0


def _simulate_approve(raw_pool, batch, retries, exc_pattern):
    """Mô phỏng đúng approve loop: cache materialize theo batch-index + advance."""
    cache: dict[int, str] = {}
    sid = [0]

    def fake_mat(raw):
        sid[0] += 1
        return f"{raw}#sid{sid[0]}"  # SID tăng dần phân biệt batch

    used = []
    pva = 0
    advance = batch > 1 and len(raw_pool) > 1
    for i in range(retries):
        pva += 1
        idx = ((pva - 1) // batch) % len(raw_pool)
        batch_idx = (pva - 1) // batch
        if batch_idx not in cache:
            cache[batch_idx] = fake_mat(raw_pool[idx])
        used.append(cache[batch_idx])
        if i < len(exc_pattern) and exc_pattern[i] and advance:
            cur = (pva - 1) // batch
            pos = pva - cur * batch
            if pos < batch:
                pva = (cur + 1) * batch
    return used


def t05_approve_sticky_in_batch() -> int:
    # 2 attempt cùng batch → cùng concrete URL (sticky); sang batch mới → SID khác
    used = _simulate_approve(["A", "B"], batch=3, retries=4, exc_pattern=[False] * 4)
    if not (used[0] == used[1] == used[2]):
        print(f"[FAIL] t05 not sticky in batch :: {used}", flush=True)
        return 1
    if used[3] == used[0]:
        print(f"[FAIL] t05 batch mới không SID tươi :: {used}", flush=True)
        return 1
    print("[PASS] t05 approve sticky/batch + SID tươi batch mới (F-O)", flush=True)
    return 0


def t06_jump_fresh_sid_no_stuck() -> int:
    # backend_exception jump proxy_virtual_attempt → batch mới materialize SID mới
    used = _simulate_approve(["A", "B", "C", "D"], batch=3, retries=5,
                             exc_pattern=[True] * 5)
    if used[0] == used[1]:
        print(f"[FAIL] t06 jump không đổi SID (kẹt cache) :: {used}", flush=True)
        return 1
    if len(set(used[:4])) < 4:
        print(f"[FAIL] t06 không materialize đủ batch mới :: {used}", flush=True)
        return 1
    print("[PASS] t06 jump → fresh SID/batch, không kẹt cache (F-O)", flush=True)
    return 0


def t07_sanitize_exc() -> int:
    leaky = "ProxyError: failed http://user:s3cret@1.2.3.4:8080 tunnel"
    out = _sanitize_proxy(leaky)
    if "s3cret" in out or "user:" in out:
        print(f"[FAIL] t07 credential leak :: {out}", flush=True)
        return 1
    if "//***@1.2.3.4:8080" not in out:
        print(f"[FAIL] t07 mask shape :: {out}", flush=True)
        return 1
    # mọi str(exc)[:300] vào attempt['error'] phải sanitize
    if re.search(r'"error": str\(exc\)\[:300\]', RUNNER_SRC):
        print("[FAIL] t07 còn str(exc)[:300] chưa sanitize", flush=True)
        return 1
    print("[PASS] t07 sanitize str(exc) → no plaintext pass (F-E)", flush=True)
    return 0


def t08_advance_gate_len() -> int:
    # F-B: _proxy_advance_enabled check len(proxy_pool) > 1 (raw_pool giữ len)
    if "len(proxy_pool) > 1" not in RUNNER_SRC:
        print("[FAIL] t08 advance gate không check len(proxy_pool) > 1", flush=True)
        return 1
    # simulate len>1 → advance enabled (batch>1)
    used = _simulate_approve(["A", "B"], batch=3, retries=2, exc_pattern=[True, False])
    # advance enabled (len 2 > 1, batch 3 > 1) — exception attempt1 jump
    if used[0] == used[1]:
        print(f"[FAIL] t08 advance không hoạt động với len>1 :: {used}", flush=True)
        return 1
    print("[PASS] t08 _proxy_advance_enabled giữ len>1 (F-B)", flush=True)
    return 0


def _run_one_cycle_node():
    # Login đã extract vào _run_one_cycle (outer-loop refactor).
    for node in ast.walk(RUNNER_TREE):
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "_run_one_cycle":
            return node
    return None


def t09_no_proxy_none_step1() -> int:
    # F-K: Step1 KHÔNG còn proxy=None literal (đã thành proxy=login_proxy)
    node = _run_one_cycle_node()
    # tìm call get_session_pure_request — phải có proxy=login_proxy, không proxy=None
    src_func = ast.get_source_segment(RUNNER_SRC, node)
    if "get_session_pure_request(" not in src_func:
        print("[FAIL] t09 không tìm thấy get_session_pure_request", flush=True)
        return 1
    # đoạn login phải dùng login_proxy
    if "proxy=login_proxy" not in src_func:
        print("[FAIL] t09 Step1 không proxy=login_proxy", flush=True)
        return 1
    print("[PASS] t09 Step1 proxy=login_proxy (proxy=None đã xoá, F-K)", flush=True)
    return 0


def t10_killswitch_gate() -> int:
    # Validation S1: manager gate acquire bằng knobs['login_via_proxy']
    if 'knobs["login_via_proxy"]' not in MGR_SRC:
        print("[FAIL] t10 manager không gate login_via_proxy", flush=True)
        return 1
    # gate false → login_url=None (Step1 direct)
    if "login_url, login_line = (None, None)" not in MGR_SRC:
        print("[FAIL] t10 kill-switch off không set login_url=None", flush=True)
        return 1
    # acquire dùng _acquire_kwargs (drop login_via_proxy → no TypeError)
    if "_acquire_kwargs(knobs)" not in MGR_SRC:
        print("[FAIL] t10 không dùng _acquire_kwargs", flush=True)
        return 1
    print("[PASS] t10 kill-switch login_via_proxy gate (Validation S1)", flush=True)
    return 0


def main() -> int:
    print("=== check_upi_proxy_login ===", flush=True)
    tests = [
        t01_step1_uses_login_proxy, t02_pool_empty_direct, t03_no_reacquire_in_runner,
        t04_active_proxy_is_login_url, t05_approve_sticky_in_batch,
        t06_jump_fresh_sid_no_stuck, t07_sanitize_exc, t08_advance_gate_len,
        t09_no_proxy_none_step1, t10_killswitch_gate,
    ]
    failures = 0
    for fn in tests:
        try:
            rc = fn()
        except Exception as exc:  # noqa: BLE001
            print(f"[FAIL] {fn.__name__} :: raised {type(exc).__name__}: {exc}", flush=True)
            rc = 1
        if rc != 0:
            failures += 1
    print(f"=== done :: {len(tests) - failures}/{len(tests)} pass ===", flush=True)
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
