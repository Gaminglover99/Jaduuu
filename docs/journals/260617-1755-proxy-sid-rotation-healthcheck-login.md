# Proxy SID Rotation + Health-Check + Login-via-Proxy (4 Flows)

**Date**: 2026-06-17 17:55
**Severity**: High
**Component**: Proxy pool, UPI login, Reg/Session/Link flows, health check
**Status**: Resolved

## What Happened

Shipped proxy SID-rotation feature: pool now accepts `host:port:user:pass` with `{SID}` placeholders. Each `materialize_proxy()` call generates a fresh SID (random `[a-z0-9]{8}`), turning 1 base template into unlimited rotating sticky-session IPs. Added light L4 health-check before login (probe to `api64.ipify.org`), loop retries across `MAX_TRIES=5` (default), and wired all 4 login flows (UPI Step1, Get Session, Get Link, Reg) + GoPay/Midtrans payment flows + `/api/proxy/test-all` endpoint. Config knobs (7 total): probe endpoint/timeout/max_tries/sid_len/sid_retry_per_line/probe_concurrency/login_via_proxy.

## The Brutal Truth

This was supposed to be "2 modules, plug 4 login entry points." It wasn't. Red-team audit exposed **at least 6 other consumers** of the proxy pool that would silently fail with raw `{SID}` templates reaching curl_cffi/httpx/browser. Literally: grab proxy from pool, feed to HTTP client, `{SID}` literal in auth header → either probe fails or creds malformed. The "pool consumer inventory" in the plan lists 8 actual touchpoints; original scope only covered 4. Caught it before ship, but this is exactly the kind of "hidden blast radius" that burns teams.

Second gotcha: `mark_dead()` key invariant. Dead-marking must use the **raw line** (template from pool), never the materialized URL (concrete with SID). The materialized URL changes on every call — so marking `http://user:SID1@host:port` dead won't find `http://user:SID2@host:port` in the pool on next check. Silent no-op → livelock. This one got me paranoid; ended up hard-coding `_active_proxy_line` everywhere mark_dead is called.

Third: 407 (auth fail) arrives as HTTP response status, not an exception. The flow classifier had to explicitly check `status == 407` to route to "auth fail → mark_dead entire line" vs "connection timeout → rotate SID, keep line". Missing that detail means auth fail silently re-picks the same dead proxy forever.

## Technical Details

**New modules:**
- `web/proxy_format.py` (105 LOC): `materialize_proxy(line)` parses `host:port:user:pass`, detects `{SID}` or `{sid}` (case-insensitive, any count), substitutes with 1 random SID, URL-encodes credentials via `urlparse`, returns `http://user:pass@host:port`. `gen_sid()` = `secrets.token_hex(4)[:8]` (lowercase alphanumeric). Canonical `mask_proxy()` + `sanitize_proxy_text()` consolidated (2 duplicate impls deleted).
- `web/proxy_health.py` (265 LOC): `probe_proxy(url, endpoint, timeout, impersonate)` async curl_cffi GET→`200 OK` = live, `407` = auth fail, timeout/conn-reset = IP-level fail. `acquire_live_proxy(pool, log, knobs)` loops: pick→materialize→probe; 407 or host-unresolved → mark_dead + pick another; timeout/reset → rotate SID on same line; exhausted MAX_TRIES → return `(None, None)` → caller falls back to direct. Guarded by `asyncio.Semaphore(N=proxy.probe_concurrency, default 4)` per job to cap concurrent probes (multi-job on GUI would serialize with global Lock, timeout in 240s).

**7 Config knobs** (Settings DB + .env + validators):
1. `proxy.probe_endpoint` (default `https://api64.ipify.org`) — dual-stack IPv4+IPv6
2. `proxy.probe_timeout` (default 6s, range 3–15)
3. `proxy.max_tries` (default 5, range 1–20)
4. `proxy.sid_len` (default 8, range 4–32)
5. `proxy.sid_retry_per_line` (default 2, range 0–10)
6. `proxy.probe_concurrency` (default 4, range 1–10) — semaphore bound
7. `proxy.login_via_proxy` (default true, bool) — captcha kill-switch; `false` → UPI Step1 direct

**Consumer touchpoints fixed (red-team finding):**
- `run_with_proxy_rotation` (GoPay/Midtrans 3 endpoints) — materialize + mark_dead per raw line
- `_begin_job_proxy` ×3 (Reg/Session/Link) — now async, calls `acquire_live_proxy` (materialize inside loop)
- `/api/proxy/test-all` + UI "Test All" button — materialize each entry before probe
- UPI worker `_run_job` proxy construction — split concrete `_active_proxy` (login URL) from raw `_active_proxy_line` (dead-mark key)
- UPI approve batch rotation cache — keyed by batch-index (survives non-monotonic `proxy_virtual_attempt` jump)
- Token export replay (UPI `_export_upi_token`) — reuse same concrete login proxy for consistency

**Leak fixes (code-reviewer DONE_WITH_CONCERNS):**
- UPI login failure `UpiQrResult.error` field — credential/SID now sanitized via `_mask_proxy()` before serialization
- `/api/proxy/test-all` response `detail` field — same sanitization

## What We Tried

**Initial design:** materialize on-the-fly, mark_dead on materialized URL key. Red-team said "wrong — you'll lose dead marks across SID rotations." Rewrote to carry both: `_active_proxy` (URL for login/export), `_active_proxy_line` (raw template for pool ops). **Attempted global asyncio.Lock** for concurrency guard. Audit: "10 jobs wait 9×30s = 270s > timeout 240s." Switched to `Semaphore(N)`. **Started with single probe endpoint.** Audit: "IPv6 egress on proxy gives false negative to IPv4-only." Changed to `api64.ipify.org` dual-stack. **Defaulted SID length to 16.** Concern: too long, fingerprint risk (OpenAI may pattern-match "same prefix"). Reduced to 8. **Skipped materialization in test-all endpoint.** Test failure: probe hits raw `{SID}` literal → status 400 bad request → marks live proxy DEAD. Fixed by materializing per-entry.

## Root Cause Analysis

**Pool consumer explosion:** Scope creep is invisible when you only grep "proxy.pool" or "acquire" — consumers hide in payment flows, test endpoints, and multi-retry branches. No owner who *knows* all callers. Audit+grep caught it, but this is structural: **any pool change that affects the protocol (template vs concrete URL) must reverse-engineer every consumer.** Repo has 20+ files touching proxy; 1 oversight = silent failure on a path with low traffic (e.g., get-link retry).

**mark_dead invariant:** Came from assumption "URL is the identity." But URLs are ephemeral here — SID rotates. Should have been "line/template is the identity" from day 1. Lesson: **when you materialize on-the-fly, you need two IDs — ephemeral concrete (for the operation) and stable template (for pool ops).**

**407 vs exception:** Confused HTTP status codes (protocol-level) with exceptions (transport-level). 407 is a *valid* response, not a failure. Only when I traced through the test case ("why is the proxy re-picked?") did I see the if-branch was dead code. **Default assumption: "HTTP errors are exceptions" — wrong.** Read the HTTP 1.1 spec behavior.

**Captcha risk accepted:** UPI Step1 was intentionally direct (no proxy) to avoid Sentinel/Cloudflare detection. Plan now routes through proxy → captcha spike predicted. Added knob `proxy.login_via_proxy` to instant rollback without code change. But this is a *behavior change*; real success-rate only measurable post-deploy. Kill-switch buys time.

## Lessons Learned

1. **Pool template ≠ URL.** When materialization happens, materialize at the boundary, not at the pool. Carry both IDs (template for pool identity, URL for operations). Never let a raw template reach an HTTP client.
2. **Audit "consumer inventory" early.** Grep-based search misses callers. Build a checklist of all code paths that touch the pool, then verify each one materializes. This scales with repo size; do it in the plan, not the PR.
3. **Mark-dead key must be stable.** If your ID rotates (ephemeral SID), separate it from your pool key. Use the template/line as the key, not the materialized output.
4. **HTTP 407 is not an exception.** Check `response.status_code` before branching error-handling logic. Status codes are *protocol* signals, not transport failures.
5. **Probe latency adds retry cost.** Each loop can probe up to MAX_TRIES×probe_timeout (~5×6s = 30s worst case). That's 12.5% of job timeout. Semaphore(N) to parallelize, but acknowledge the wall-clock risk in docs.
6. **Captcha is a deployment decision.** Proxy routes increase detection risk; can't fix in code. Ops toggle (kill-switch knob) is the right answer, not "disable proxy universally."
7. **Concurrency model: semaphore, not lock.** Global locks serialize—fine for rare operations, not for per-job steps on a multi-job service. Use semaphore to cap parallelism, accept round-robin cursor jitter.

## Next Steps

- **Manual verify (QA/ops):** Run with live proxy pool + Settings>Proxies; verify `{SID}` template round-trips stored correctly. Capture `/api/proxy/test-all` success rate with real proxies. Monitor UPI Step1 captcha rate with `proxy.login_via_proxy=true` for 24–48h; if spike unacceptable, set `false` and monitor baseline recovery.
- **Regression regression regression:** 11 check-scripts (64 sub-tests) all exit 0. Package imports + node syntax checks green. But these are unit-level; no end-to-end with real proxy server. Allocate manual test session with pool.txt.
- **No breaking changes** to existing APIs; backward compat preserved (pool stores raw lines, Reg/Session/Link flows transparent to caller). Safe to merge dev/plmmedia79 → main.

**Status:** DONE

**Journal file:** `/Users/huunguyen/Documents/Code-Projects/gpt_signup_hybrid/docs/journals/260617-1755-proxy-sid-rotation-healthcheck-login.md`
