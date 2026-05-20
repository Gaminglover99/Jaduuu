# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Setup

```bash
# One-command setup (macOS/Linux)
bash setup.sh

# Manual setup
python3 -m venv .venv
.venv/bin/pip install pydantic typer httpx "curl_cffi>=0.7" pyotp fastapi uvicorn camoufox playwright
.venv/bin/playwright install firefox
.venv/bin/python -m camoufox fetch
mkdir -p runtime/profiles/template runtime/profiles/camoufox_template runtime/sessions runtime/outlook_state
cp .env.example .env
```

## Running

```bash
# Web UI (primary interface)
.venv/bin/python -m gpt_signup_hybrid web --port 8089

# CLI signup — Outlook combo
.venv/bin/python -m gpt_signup_hybrid signup \
  --outlook-combo "user@hotmail.com|pass|refresh_token|client_id"

# CLI signup — Worker (iCloud relay)
.venv/bin/python -m gpt_signup_hybrid signup \
  --email user@icloud.com \
  --mail-provider worker \
  --logs-url https://your-worker.workers.dev/logs \
  --api-key your_token

# Other CLI commands
.venv/bin/python -m gpt_signup_hybrid totp <SECRET>
.venv/bin/python -m gpt_signup_hybrid enable-2fa --session-file runtime/sessions/<file>.json
.venv/bin/python -m gpt_signup_hybrid pool-status pool.txt
```

## Architecture

The tool automates ChatGPT account registration in three sequential phases, all orchestrated by `signup.py:run_signup()`:

**Phase 1 — Browser (`browser_phase.py`):** Camoufox (anti-detect Firefox via Playwright) navigates `auth.openai.com`, fills registration form, waits for OTP from the mail provider, submits it, and completes onboarding. Returns a `BrowserHandoff` (cookies, OAuth state/callback URL, device ID) for Phase 2.

**Phase 2 — HTTP (`http_phase.py`):** Uses `curl_cffi` (TLS fingerprint spoofing) with the cookies and callback URL from Phase 1 to hit `/api/auth/session` and extract `session_token` + `access_token`.

**Phase 3 — MFA (`mfa_phase.py`):** Optional. Enrolls TOTP via `POST /backend-api/accounts/mfa/enroll` using the access token from Phase 2.

**Mail providers (`mail_providers.py`):** Two implementations behind the `MailProvider` protocol:
- `OutlookMailProvider` — Microsoft Graph API, reads OTP from Hotmail/Outlook inbox using a `refresh_token|client_id` combo. Refresh tokens rotate on use; state is persisted to `runtime/outlook_state/`.
- `WorkerMailProvider` — Polls a Cloudflare Worker endpoint for OTP (used for iCloud Mail relay).

**Web layer (`web/`):** FastAPI server (`server.py`) + `JobManager`/`SessionJobManager` (`manager.py`) implementing a worker pool with asyncio concurrency bounded by `HYBRID_MAX_CONCURRENT`. Jobs are broadcast to clients via SSE (`/api/events`). Mail modes are registered in `web/mail_modes.py`.

**Data flow:** `SignupRequest` (input) → `BrowserHandoff` (Phase 1 output / Phase 2 input) → `SignupResult` (final output saved to `runtime/sessions/`).

## Key Configuration

`.env` variables (see `.env.example`):

| Variable | Default | Notes |
|---|---|---|
| `HYBRID_MAX_CONCURRENT` | `2` | Web UI job concurrency (1–10) |
| `HYBRID_JOB_TIMEOUT` | `240` | Must be > `otp_timeout_seconds` (default 180) |
| `HYBRID_OUTLOOK_PROXY` | `` | Proxy for Microsoft Graph API only |
| `BROWSER_ENGINE` | `camoufox` | `camoufox` or `playwright` |
| `BROWSER_HEADLESS` | `false` | Headless increases detection risk |
| `BROWSER_USE_PROFILE_TEMPLATE` | `true` | Clone profile from template dir per job |

## Important Constraints

- **Headless is not recommended** — Cloudflare/Sentinel detection is significantly higher in headless mode. Default is headed.
- **Outlook refresh tokens rotate** — every successful Graph API call updates the token; state must be persisted to `runtime/outlook_state/`.
- **OTP timeout is 180s by default** — `HYBRID_JOB_TIMEOUT` must exceed this.
- **`curl_cffi` impersonation must match the browser** — `user_agent` and `impersonate` in `SignupRequest` must match the Camoufox Firefox version used in Phase 1 (default: `firefox135`).
- **Python 3.11+ required** — uses `from __future__ import annotations` and modern typing throughout.
- **No test suite** — there are no automated tests; validate changes manually via the CLI or Web UI.
