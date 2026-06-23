"""Check cho UPI export combo Plus/Free buckets.

Phase 1 (manager logic):
  TC-01  Plus: success + plan_check.is_plus=True.
  TC-02  Plus: error + plan_check.is_plus=True (verify tay).
  TC-03  Free + unchecked: success + plan_check=None.
  TC-04  Free, KHÔNG unchecked: success + plan_check.is_plus=False (đã check).
  TC-05  Free, KHÔNG unchecked: error + plan_check=None (chỉ success mới đếm).
  TC-06  cancelled -> Free.
  TC-07  queued/running -> không xuất hiện.
  TC-08  secret None -> line kết thúc '|'.
  TC-09  Job rác (<invalid>/password rỗng) -> 0 dòng.
  TC-10  Dedup cross-bucket: cùng email cancelled(Free)+success+is_plus(Plus)
         -> chỉ Plus, không Free.
  TC-11  Dedup cùng bucket Free: cùng email 2 job Free -> 1 dòng (last-wins).
  TC-12  export_buckets SYNC (không phải coroutine), không mutate jobs/order.

Phase 2 (server endpoint) — thêm sau:
  TC-20  GET /api/upi/export không token -> 401 (qua TestClient).
  TC-21  có token -> 200.
  TC-22  bind non-loopback -> 403; loopback -> 200.
  TC-23  shape JSON + Cache-Control: no-store.
"""

from __future__ import annotations

import ast
import inspect
import os
import sys
import tempfile
import textwrap
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# Set env TRƯỚC khi import server (Phase 2): DB tmp + auth token cố định.
_TMPDIR = tempfile.mkdtemp(prefix="gsh_upi_export_")
os.environ.setdefault("GSH_DB_PATH", str(Path(_TMPDIR) / "data.db"))
os.environ.setdefault("GPT_SIGNUP_WEB_TOKEN", "test-token-export")

sys.path.insert(0, str(ROOT.parent))
from gpt_signup_hybrid.db import get_engine as _get_engine_init  # noqa: E402

_get_engine_init(db_path=os.environ["GSH_DB_PATH"])


def _mk_manager():
    from gpt_signup_hybrid.web.manager import UpiJobManager

    return UpiJobManager()


def _add_job(um, *, jid, email, password="pw", secret=None, status, plan_check=None):
    from gpt_signup_hybrid.web.manager import UpiJob

    job = UpiJob(id=jid, email=email, password=password, secret=secret, status=status)
    job.plan_check = plan_check
    um.jobs[jid] = job
    um.order.append(jid)
    return job


# ── Phase 1 ──────────────────────────────────────────────────────────────


def t01_plus_success_isplus() -> int:
    um = _mk_manager()
    _add_job(um, jid="j1", email="a@b.c", status="success",
             plan_check={"ok": True, "is_plus": True})
    r = um.export_buckets()
    if r["plus"] == ["a@b.c|pw|"] and r["free"] == [] and r["plus_count"] == 1:
        print("[PASS] TC-01 plus success+is_plus", flush=True)
        return 0
    print(f"[FAIL] TC-01 :: {r}", flush=True)
    return 1


def t02_plus_error_isplus() -> int:
    um = _mk_manager()
    _add_job(um, jid="j1", email="a@b.c", status="error",
             plan_check={"is_plus": True})
    r = um.export_buckets()
    if r["plus_count"] == 1 and r["free_count"] == 0:
        print("[PASS] TC-02 plus error+is_plus (verify tay)", flush=True)
        return 0
    print(f"[FAIL] TC-02 :: {r}", flush=True)
    return 1


def t03_free_unchecked() -> int:
    um = _mk_manager()
    _add_job(um, jid="j1", email="a@b.c", status="success", plan_check=None)
    r = um.export_buckets()
    if r["free_count"] == 1 and r["plus_count"] == 0 and r["unchecked_count"] == 1:
        print("[PASS] TC-03 free + unchecked (success+plan_check None)", flush=True)
        return 0
    print(f"[FAIL] TC-03 :: {r}", flush=True)
    return 1


def t04_free_checked_notplus() -> int:
    um = _mk_manager()
    _add_job(um, jid="j1", email="a@b.c", status="success",
             plan_check={"ok": False, "is_plus": False})
    r = um.export_buckets()
    if r["free_count"] == 1 and r["unchecked_count"] == 0:
        print("[PASS] TC-04 free checked-notplus, unchecked=0", flush=True)
        return 0
    print(f"[FAIL] TC-04 :: {r}", flush=True)
    return 1


def t05_free_error_none_no_unchecked() -> int:
    um = _mk_manager()
    _add_job(um, jid="j1", email="a@b.c", status="error", plan_check=None)
    r = um.export_buckets()
    if r["free_count"] == 1 and r["unchecked_count"] == 0:
        print("[PASS] TC-05 error+None -> free, unchecked=0", flush=True)
        return 0
    print(f"[FAIL] TC-05 :: {r}", flush=True)
    return 1


def t06_cancelled_free() -> int:
    um = _mk_manager()
    _add_job(um, jid="j1", email="a@b.c", status="cancelled", plan_check=None)
    r = um.export_buckets()
    if r["free_count"] == 1 and r["unchecked_count"] == 0:
        print("[PASS] TC-06 cancelled -> free", flush=True)
        return 0
    print(f"[FAIL] TC-06 :: {r}", flush=True)
    return 1


def t07_queued_running_skipped() -> int:
    um = _mk_manager()
    _add_job(um, jid="j1", email="q@b.c", status="queued")
    _add_job(um, jid="j2", email="r@b.c", status="running")
    r = um.export_buckets()
    if r["plus_count"] == 0 and r["free_count"] == 0:
        print("[PASS] TC-07 queued/running skipped", flush=True)
        return 0
    print(f"[FAIL] TC-07 :: {r}", flush=True)
    return 1


def t08_secret_trailing_pipe() -> int:
    um = _mk_manager()
    _add_job(um, jid="j1", email="a@b.c", password="pw", secret="ABC123",
             status="success", plan_check={"is_plus": True})
    _add_job(um, jid="j2", email="d@e.f", password="pw2", secret=None,
             status="success", plan_check={"is_plus": True})
    r = um.export_buckets()
    if "a@b.c|pw|ABC123" in r["plus"] and "d@e.f|pw2|" in r["plus"]:
        print("[PASS] TC-08 secret None -> trailing pipe", flush=True)
        return 0
    print(f"[FAIL] TC-08 :: {r}", flush=True)
    return 1


def t09_garbage_skipped() -> int:
    um = _mk_manager()
    _add_job(um, jid="j1", email="<invalid>", password="", status="error")
    _add_job(um, jid="j2", email="noat", password="pw", status="error")
    _add_job(um, jid="j3", email="a@b.c", password="", status="success")
    r = um.export_buckets()
    if r["plus_count"] == 0 and r["free_count"] == 0:
        print("[PASS] TC-09 garbage (invalid/empty pw) -> 0 dòng", flush=True)
        return 0
    print(f"[FAIL] TC-09 :: {r}", flush=True)
    return 1


def t10_dedup_cross_bucket() -> int:
    um = _mk_manager()
    # job cancelled trước (Free), rồi resubmit success+is_plus (Plus)
    _add_job(um, jid="j1", email="dup@b.c", status="cancelled", plan_check=None)
    _add_job(um, jid="j2", email="dup@b.c", status="success",
             plan_check={"is_plus": True})
    r = um.export_buckets()
    in_plus = any("dup@b.c" in ln for ln in r["plus"])
    in_free = any("dup@b.c" in ln for ln in r["free"])
    if in_plus and not in_free and r["plus_count"] == 1 and r["free_count"] == 0:
        print("[PASS] TC-10 dedup cross-bucket (Plus thắng Free)", flush=True)
        return 0
    print(f"[FAIL] TC-10 :: {r}", flush=True)
    return 1


def t11_dedup_same_bucket_lastwins() -> int:
    um = _mk_manager()
    _add_job(um, jid="j1", email="dup@b.c", password="old", status="cancelled")
    _add_job(um, jid="j2", email="dup@b.c", password="new", status="success",
             plan_check={"is_plus": False})
    r = um.export_buckets()
    if r["free"] == ["dup@b.c|new|"] and r["free_count"] == 1:
        print("[PASS] TC-11 dedup same bucket Free (last-wins)", flush=True)
        return 0
    print(f"[FAIL] TC-11 :: {r}", flush=True)
    return 1


def t12_sync_no_mutate() -> int:
    from gpt_signup_hybrid.web.manager import UpiJobManager

    if inspect.iscoroutinefunction(UpiJobManager.export_buckets):
        print("[FAIL] TC-12 :: export_buckets phải SYNC, không coroutine", flush=True)
        return 1
    tree = ast.parse(textwrap.dedent(inspect.getsource(UpiJobManager.export_buckets)))
    if any(isinstance(n, ast.Await) for n in ast.walk(tree)):
        print("[FAIL] TC-12 :: export_buckets chứa await", flush=True)
        return 1
    um = _mk_manager()
    _add_job(um, jid="j1", email="a@b.c", status="success",
             plan_check={"is_plus": True})
    before_jobs = dict(um.jobs)
    before_order = list(um.order)
    um.export_buckets()
    if um.jobs == before_jobs and um.order == before_order:
        print("[PASS] TC-12 sync + no mutate state", flush=True)
        return 0
    print("[FAIL] TC-12 :: export_buckets mutate jobs/order", flush=True)
    return 1


# ── Phase 2 (server endpoint) ──────────────────────────────────────────────

_HEADERS = {"X-API-Token": os.environ["GPT_SIGNUP_WEB_TOKEN"]}


def _client():
    from fastapi.testclient import TestClient
    from gpt_signup_hybrid.web import server as srv

    return TestClient(srv.app), srv


def t20_export_no_token_401() -> int:
    client, _ = _client()
    r = client.get("/api/upi/export")
    if r.status_code == 401:
        print("[PASS] TC-20 export no token -> 401 (qua middleware)", flush=True)
        return 0
    print(f"[FAIL] TC-20 :: expect 401 got {r.status_code}", flush=True)
    return 1


def t21_export_with_token_200() -> int:
    client, srv = _client()
    srv.set_loopback_bind(True)
    r = client.get("/api/upi/export", headers=_HEADERS)
    if r.status_code == 200:
        print("[PASS] TC-21 export with token -> 200", flush=True)
        return 0
    print(f"[FAIL] TC-21 :: expect 200 got {r.status_code}: {r.text[:200]}", flush=True)
    return 1


def t22_loopback_gate() -> int:
    client, srv = _client()
    os.environ.pop("GSH_ALLOW_EXPORT", None)  # đảm bảo gate active
    try:
        srv.set_loopback_bind(False)
        r403 = client.get("/api/upi/export", headers=_HEADERS)
        srv.set_loopback_bind(True)
        r200 = client.get("/api/upi/export", headers=_HEADERS)
        if r403.status_code == 403 and r200.status_code == 200:
            print("[PASS] TC-22 non-loopback -> 403, loopback -> 200", flush=True)
            return 0
        print(f"[FAIL] TC-22 :: 403={r403.status_code} 200={r200.status_code}", flush=True)
        return 1
    finally:
        srv.set_loopback_bind(True)  # reset module-global state


def t24_export_allow_env_override() -> int:
    """GSH_ALLOW_EXPORT=1 mở export cả khi bind non-loopback (Docker loopback-publish)."""
    client, srv = _client()
    try:
        srv.set_loopback_bind(False)
        os.environ["GSH_ALLOW_EXPORT"] = "1"
        r_allow = client.get("/api/upi/export", headers=_HEADERS)
        os.environ.pop("GSH_ALLOW_EXPORT", None)
        r_block = client.get("/api/upi/export", headers=_HEADERS)
        if r_allow.status_code == 200 and r_block.status_code == 403:
            print("[PASS] TC-24 GSH_ALLOW_EXPORT=1 -> 200, unset -> 403", flush=True)
            return 0
        print(f"[FAIL] TC-24 :: allow={r_allow.status_code} block={r_block.status_code}", flush=True)
        return 1
    finally:
        os.environ.pop("GSH_ALLOW_EXPORT", None)
        srv.set_loopback_bind(True)


def t23_shape_and_nostore() -> int:
    client, srv = _client()
    srv.set_loopback_bind(True)
    um = srv.get_upi_manager()
    _add_job(um, jid="ex_plus", email="plus@b.c", password="pw1", secret="S",
             status="success", plan_check={"is_plus": True})
    _add_job(um, jid="ex_free", email="free@b.c", password="pw2",
             status="success", plan_check=None)
    r = client.get("/api/upi/export", headers=_HEADERS)
    if r.status_code != 200:
        print(f"[FAIL] TC-23 :: status {r.status_code}", flush=True)
        return 1
    d = r.json()
    keys = {"plus", "free", "plus_count", "free_count", "unchecked_count"}
    if not keys.issubset(d):
        print(f"[FAIL] TC-23 :: thiếu keys {keys - set(d)}", flush=True)
        return 1
    if not isinstance(d["plus"], str) or not isinstance(d["free"], str):
        print("[FAIL] TC-23 :: plus/free phải là str", flush=True)
        return 1
    if "plus@b.c|pw1|S" not in d["plus"] or "free@b.c|pw2|" not in d["free"]:
        print(f"[FAIL] TC-23 :: nội dung sai {d}", flush=True)
        return 1
    if d["unchecked_count"] < 1:
        print(f"[FAIL] TC-23 :: unchecked_count={d['unchecked_count']}", flush=True)
        return 1
    if r.headers.get("Cache-Control") != "no-store":
        print(f"[FAIL] TC-23 :: Cache-Control={r.headers.get('Cache-Control')!r}", flush=True)
        return 1
    print("[PASS] TC-23 shape + no-store + nội dung đúng", flush=True)
    return 0


def main() -> int:
    print("=== check_upi_export_buckets ===", flush=True)
    tests = [
        t01_plus_success_isplus,
        t02_plus_error_isplus,
        t03_free_unchecked,
        t04_free_checked_notplus,
        t05_free_error_none_no_unchecked,
        t06_cancelled_free,
        t07_queued_running_skipped,
        t08_secret_trailing_pipe,
        t09_garbage_skipped,
        t10_dedup_cross_bucket,
        t11_dedup_same_bucket_lastwins,
        t12_sync_no_mutate,
        t20_export_no_token_401,
        t21_export_with_token_200,
        t22_loopback_gate,
        t23_shape_and_nostore,
        t24_export_allow_env_override,
    ]
    fails = 0
    for t in tests:
        try:
            rc = t()
        except Exception as exc:  # noqa: BLE001
            print(f"[FAIL] {t.__name__} :: exception {exc!r}", flush=True)
            rc = 1
        if rc:
            fails += 1
    print(f"=== done :: {len(tests) - fails}/{len(tests)} pass ===", flush=True)
    return 0 if fails == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
