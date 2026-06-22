"""UPI QR runner — reusable async function lấy QR cho 1 ChatGPT Plus IN account.

Tách từ ``test/probe_upi_qr.py`` để ``UpiJobManager`` (web UI) gọi cho từng
account. Logic giống probe nhưng:
    - Không in stdout / không tạo artifact JSON.
    - Trả dict result + log qua callback.
    - Hardcoded các knob theo yêu cầu UI:
        promo=True, proxy_from_step=3, do_confirm=True, do_approve=True,
        approve_delay=3.0, approve_proxy_batch=3,
        approve_backend_exception_consecutive=0  (DISABLED — 0 nghĩa là không
            bao giờ fatal-break vì backend_exception flaky; loop chỉ dừng
            khi approved hoặc hết approve_retries),
        confirm_variants=("qr_code", "empty", "flow_qr", "intent")
    - Configurable: approve_retries (caller truyền vào).

Public:
    run_upi_qr_probe(...)           — entry point per-job
    UpiQrResult                     — dataclass kết quả
    UpiQrError                      — fatal error
"""
from __future__ import annotations

import asyncio
import base64
import json
import time
import uuid
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path
from time import monotonic
from typing import Any, Awaitable, Callable

from ..user_agent_profile import CURL_IMPERSONATE_PRIMARY as _IMPERSONATE
from .proxy_format import materialize_proxy
from .proxy_format import sanitize_proxy_text as _sanitize_proxy  # canonical (DRY, F-E)


def _safe_materialize(line: str | None) -> str | None:
    """materialize_proxy nhưng nuốt ValueError (format rác) → None (direct)."""
    if not line:
        return None
    try:
        return materialize_proxy(line)
    except ValueError:
        return None

# Hardcoded knobs — fix cứng theo spec UI (không expose ra Settings).
PROMO: bool = True
PROXY_FROM_STEP: int = 3
DO_CONFIRM: bool = True
DO_APPROVE: bool = True
APPROVE_DELAY: float = 2.0
APPROVE_PROXY_BATCH: int = 2
# Số lần `result=exception http=200` LIÊN TIẾP để fatal-break approve loop.
# Default = 0 → DISABLED: backend_exception KHÔNG bao giờ làm dừng sớm; loop
# chỉ dừng khi `approved=True` hoặc hết `approve_retries` user cấu hình.
# Lý do: Stripe approve có thể trả exception flaky cả trăm lần liên tiếp rồi
# tự khỏi — checkout đã pass (có cs_live_...), không có lý do gì hủy session
# vì server-side hiccup. Logic advance proxy ở dưới vẫn hoạt động độc lập với
# threshold này, nên vẫn skip qua proxy đang bị Stripe throttle bình thường.
# Đặt > 0 chỉ khi cần kill switch chống loop vô tận trong môi trường test.
APPROVE_BACKEND_EXCEPTION_CONSECUTIVE: int = 0
CONFIRM_VARIANTS: tuple[str, ...] = ("qr_code", "empty", "flow_qr", "intent")
# Cooldown (giây) giữa 2 outer-cycle re-login khi all-blocked. Phá burst-signature
# login để tránh khuếch đại lockout do login-spam. Patch về 0 trong test.
INTER_CYCLE_COOLDOWN: float = 10.0

LogFn = Callable[[str], None]


# ─────────────────────────────────────────────────────────────────────
# Data classes
# ─────────────────────────────────────────────────────────────────────


@dataclass
class UpiQrResult:
    """Kết quả 1 lần probe — đủ để render UI (có QR file + summary)."""

    ok: bool
    email: str
    amount: int = 0
    return_url: str = ""
    checkout_session: str = ""
    qr_path: str | None = None       # absolute path tới PNG (None nếu render fail)
    qr_source: str | None = None     # "stripe_image" | "upi_uri" | "hosted_html"
    qr_source_url: str | None = None
    qr_reason: str | None = None     # nếu không có QR
    qr_expires_at: int | None = None  # unix seconds — QR hết hạn lúc này (None nếu không rõ)
    has_upi_uri: bool = False
    has_qr_image_url: bool = False
    confirm_attempts: list[dict[str, Any]] = field(default_factory=list)
    approve_attempts: list[dict[str, Any]] = field(default_factory=list)
    page_refresh_attempts: list[dict[str, Any]] = field(default_factory=list)
    error: str | None = None
    backend_exception_count: int = 0
    elapsed_seconds: float = 0.0
    # Auth artifacts để re-check session sau khi QR hết hạn (in-memory, KHÔNG
    # đưa vào to_dict() — caller giữ riêng, không leak ra JSON SSE/snapshot).
    access_token: str | None = field(default=None, repr=False)
    session_cookies: list[dict[str, Any]] | None = field(default=None, repr=False)
    # Concrete proxy URL dùng cho login Step1 (= IP token-export replay, F-A).
    # repr=False + KHÔNG vào to_dict() → không leak ra SSE/UI snapshot.
    proxy_used: str | None = field(default=None, repr=False)
    # Số outer-cycle đã chạy (1 = không retry; >1 = đã re-login khi all-blocked).
    cycle_count: int = 1

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "email": self.email,
            "amount": self.amount,
            "return_url": self.return_url,
            "checkout_session": self.checkout_session,
            "qr_path": self.qr_path,
            "qr_source": self.qr_source,
            "qr_source_url": self.qr_source_url,
            "qr_reason": self.qr_reason,
            "qr_expires_at": self.qr_expires_at,
            "has_upi_uri": self.has_upi_uri,
            "has_qr_image_url": self.has_qr_image_url,
            "confirm_attempts": self.confirm_attempts,
            "approve_attempts": self.approve_attempts,
            "page_refresh_attempts": self.page_refresh_attempts,
            "error": self.error,
            "backend_exception_count": self.backend_exception_count,
            "elapsed_seconds": round(self.elapsed_seconds, 2),
            "cycle_count": self.cycle_count,
        }


class UpiQrError(Exception):
    """Fatal error trong flow probe (login fail, no free offer, approve threshold...)."""


# ─────────────────────────────────────────────────────────────────────
# Constants & helpers (giữ nguyên semantics từ probe)
# ─────────────────────────────────────────────────────────────────────

_MATCH_TERMS = (
    "qr",
    "upi",
    "intent",
    "collect",
    "vpa",
    "next_action",
    "hosted_instructions",
    "image_url",
    "display_qr",
)
_SENSITIVE_PATH_TERMS = (
    "access",
    "authorization",
    "client_secret",
    "cookie",
    "key",
    "password",
    "secret",
    "token",
)


def _mask_email(email: str) -> str:
    local, sep, domain = email.partition("@")
    if not sep:
        return "***"
    if len(local) <= 3:
        return f"{local[:1]}***@{domain}"
    return f"{local[:3]}***{local[-2:]}@{domain}"


def _mask_proxy(proxy: str | None) -> str:
    """Delegate canonical proxy_format.mask_proxy (DRY — hết circular)."""
    from .proxy_format import mask_proxy
    return mask_proxy(proxy)


def _proxy_dict(proxy: str | None) -> dict[str, str] | None:
    if not proxy:
        return None
    return {"http": proxy, "https": proxy}


def _proxy_for_step(proxy: str | None, *, from_step: int, step: int) -> dict[str, str] | None:
    if proxy and step >= from_step:
        return _proxy_dict(proxy)
    return None


def _proxy_url_for_retry(
    proxies: list[str],
    *,
    from_step: int,
    step: int,
    attempt: int,
    per_proxy_attempts: int,
) -> str | None:
    if step < from_step or not proxies:
        return None
    proxy_index = ((attempt - 1) // per_proxy_attempts) % len(proxies)
    return proxies[proxy_index]


def _is_sensitive_path(path: str) -> bool:
    lower = path.lower()
    return any(term in lower for term in _SENSITIVE_PATH_TERMS)


def _short_value(value: Any, path: str) -> Any:
    if _is_sensitive_path(path):
        return "[redacted]"
    if not isinstance(value, str):
        return value
    if len(value) <= 500:
        return value
    return f"{value[:260]}...{value[-120:]}"


def _find_matches(value: Any, *, source: str, path: str = "$") -> list[dict[str, Any]]:
    matches: list[dict[str, Any]] = []
    if isinstance(value, dict):
        for key, item in value.items():
            child_path = f"{path}.{key}"
            key_lower = str(key).lower()
            if any(term in key_lower for term in _MATCH_TERMS):
                matches.append({
                    "source": source,
                    "path": child_path,
                    "kind": "key",
                    "value": _short_value(item, child_path),
                })
            matches.extend(_find_matches(item, source=source, path=child_path))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            matches.extend(_find_matches(item, source=source, path=f"{path}[{index}]"))
    elif isinstance(value, str):
        value_lower = value.lower()
        if any(term in value_lower for term in _MATCH_TERMS):
            matches.append({
                "source": source,
                "path": path,
                "kind": "value",
                "value": _short_value(value, path),
            })
    return matches


def _find_upi_uri(matches: list[dict[str, Any]]) -> str | None:
    for match in matches:
        value = match.get("value")
        if isinstance(value, str) and value.lower().startswith("upi://"):
            return value
    return None


def _find_qr_image_url(matches: list[dict[str, Any]]) -> str | None:
    for match in matches:
        value = match.get("value")
        path = str(match.get("path") or "").lower()
        if (
            isinstance(value, str)
            and value.startswith("https://")
            and "qr" in path
            and (value.endswith(".png") or value.endswith(".svg") or "qr" in value.lower())
        ):
            return value
    return None


def _find_qr_expires_at(matches: list[dict[str, Any]]) -> int | None:
    """Tìm `expires_at` (unix seconds) của QR trong next_action.

    Stripe trả object ``qr_code: {expires_at, image_url_png, image_url_svg}``
    trong ``next_action.upi_handle_redirect_or_display_qr_code``. ``_find_matches``
    bắt key ``qr_code`` (match term "qr") với value là cả dict → đọc trực tiếp.
    """
    for match in matches:
        value = match.get("value")
        if not isinstance(value, dict):
            continue
        expires_at = value.get("expires_at")
        if (
            isinstance(expires_at, int)
            and not isinstance(expires_at, bool)
            and expires_at > 0
            and ("image_url_png" in value or "image_url_svg" in value)
        ):
            return expires_at
    return None


class _PayloadMetaParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.payload_message: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() != "meta":
            return
        values = {key.lower(): value for key, value in attrs if value is not None}
        if values.get("id") == "payload":
            self.payload_message = values.get("data-message")


def _extract_hosted_instruction_upi_uri(html_text: str) -> str | None:
    parser = _PayloadMetaParser()
    parser.feed(html_text)
    message = parser.payload_message
    if not message:
        return None
    padded = message + ("=" * (-len(message) % 4))
    try:
        payload = json.loads(base64.urlsafe_b64decode(padded).decode("utf-8"))
    except Exception:
        return None
    uri = payload.get("mobile_auth_url") if isinstance(payload, dict) else None
    return uri if isinstance(uri, str) and uri.startswith("upi:") else None


def _redact_error(error: Any) -> Any:
    if not isinstance(error, dict):
        return str(error)[:500]
    allowed = {}
    for key in ("type", "code", "decline_code", "message", "param", "payment_intent"):
        if key in error:
            allowed[key] = _short_value(error.get(key), f"error.{key}")
    return allowed


def _upi_payload_for_variant(variant: str) -> dict[str, Any]:
    if variant == "flow_qr":
        return {"flow": "qr_code"}
    if variant == "qr_code":
        return {"qr_code": {}}
    if variant == "intent":
        return {"intent": "qr_code"}
    return {}


def _stripe_return_url(session_id: str) -> str:
    return f"https://checkout.stripe.com/c/pay/{session_id}"


def _extract_amount(init_data: dict[str, Any]) -> int:
    elements_options = init_data.get("elements_options")
    if isinstance(elements_options, dict) and isinstance(elements_options.get("amount"), int):
        return elements_options["amount"]
    total_summary = init_data.get("total_summary")
    if isinstance(total_summary, dict):
        for key in ("due", "total"):
            value = total_summary.get(key)
            if isinstance(value, int):
                return value
    invoice = init_data.get("invoice")
    if isinstance(invoice, dict):
        for key in ("amount_due", "total"):
            value = invoice.get(key)
            if isinstance(value, int):
                return value
    value = init_data.get("amount_total")
    return value if isinstance(value, int) else 0


def _render_qr_png(payload: str, out_path: Path) -> None:
    """Render UPI URI thành PNG. Raise nếu qrcode chưa cài."""
    import qrcode  # type: ignore[import-untyped]

    out_path.parent.mkdir(parents=True, exist_ok=True)
    image = qrcode.make(payload)
    image.save(out_path)


def _summarize_confirm(attempts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {key: a.get(key) for key in ("cycle", "variant", "http_status", "ok", "keys", "error")}
        for a in attempts
    ]


def _summarize_approve(attempts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            key: a.get(key)
            for key in (
                "cycle", "variant", "attempt", "proxy", "http_status", "ok",
                "result", "error_type", "error", "keys",
            )
        }
        for a in attempts
    ]


def _summarize_refresh(attempts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            key: a.get(key)
            for key in (
                "cycle", "attempt", "proxy", "http_status", "ok", "error_type", "error", "keys",
            )
        }
        for a in attempts
    ]


# ─────────────────────────────────────────────────────────────────────
# Log formatters — 1 dòng / bước, cột căn đều + icon status.
#
# Format chuẩn:
#   "[step] label[16ch] icon detail"
#
# Vd:
#   [2/6] checkout         ✓  cs=cs_live_a1gMta…  ui=custom
#   [6/6] approve loop     ▸  retries=500 delay=3s batch=3
#         attempt 001/500  ✗  http=403  unknown    proxy=103.116.38.17:8003
# ─────────────────────────────────────────────────────────────────────

_STEP_WIDTH = 5     # "[N/6]"
_LABEL_WIDTH = 16   # đủ chứa "confirm flow_qr" (15)
_STATUS_ICONS: dict[str, str] = {
    "ok": "✓",
    "fail": "✗",
    "warn": "⚠",
    "blocked": "⊘",
    "start": "▸",
    "retry": "↻",
    "info": "·",
    "skip": "—",
}


def _fmt_step(step: str, label: str, status: str = "info", detail: str = "") -> str:
    """Format 1 dòng log step. ``step`` không cần [..], tự thêm + pad.

    Vd: _fmt_step("2/6", "checkout", "ok", "cs=...") →
        "[2/6] checkout         ✓  cs=..."
    """
    icon = _STATUS_ICONS.get(status, " ")
    step_token = f"[{step}]".ljust(_STEP_WIDTH + 2)
    label_token = label.ljust(_LABEL_WIDTH)
    line = f"{step_token}{label_token}{icon}"
    if detail:
        line += f"  {detail}"
    return line


def _fmt_attempt(
    *, idx: int, total: int,
    http_status: Any, result: Any, proxy_mask: str,
    elapsed: float | None = None,
) -> str:
    """Format dòng 1 attempt approve/refresh.

    Vd: _fmt_attempt(idx=1, total=500, http_status=403, result="unknown", ...) →
        "      attempt 001/500  ✗  http=403  unknown     proxy=..."
    """
    icons = {
        "approved": "ok", "blocked": "blocked", "exception": "warn",
        None: "fail", "unknown": "fail",
    }
    status_key = str(result) if result is not None else None
    icon = _STATUS_ICONS.get(icons.get(status_key, "fail"), "✗")
    n = f"{idx:0>3}/{total}"
    h = f"http={'---' if http_status is None else http_status}"
    r = (str(result) if result is not None else "—").ljust(10)
    base = f"      attempt {n:<8}  {icon}  {h:<9}  {r}  proxy={proxy_mask}"
    if elapsed is not None:
        base += f"  ({elapsed:.1f}s)"
    return base


def _fmt_kv(*pairs: tuple[str, Any]) -> str:
    """Format key=value dạng inline gọn, bỏ qua None."""
    return "  ".join(f"{k}={v}" for k, v in pairs if v not in (None, ""))


def _short(value: str | None, head: int = 12) -> str:
    """Rút gọn chuỗi dài (vd cs_live_xxx…) cho dễ đọc."""
    if not value:
        return "-"
    return value if len(value) <= head else value[:head] + "…"


def _silent(_: str) -> None:
    """Nuốt log — dùng để tắt log nội bộ của pay_upi_http khi runner tự log."""


# ─────────────────────────────────────────────────────────────────────
# Stripe / ChatGPT calls (clone từ probe — KHÔNG dùng pay_upi_http chính
# để tách dependency build_token_fields khỏi flow chính, đồng thời giữ
# variant logic riêng cho QR mode).
# ─────────────────────────────────────────────────────────────────────


async def _create_chatgpt_checkout(
    sess: Any,
    *,
    access_token: str,
    log: LogFn,
    proxies: dict[str, str] | None,
) -> dict[str, Any]:
    from ..pay_upi_http import _CHATGPT_CHECKOUT_URL, _USER_AGENT, PayUpiError
    from ..user_agent_profile import (
        SEC_CH_UA as _SEC_CH_UA,
        SEC_CH_UA_MOBILE as _SEC_CH_UA_MOBILE,
        SEC_CH_UA_PLATFORM as _SEC_CH_UA_PLATFORM,
    )

    body: dict[str, Any] = {
        "entry_point": "all_plans_pricing_modal",
        "plan_name": "chatgptplusplan",
        "billing_details": {"country": "IN", "currency": "INR"},
        "checkout_ui_mode": "custom",
    }
    referer = "https://chatgpt.com/?promo_campaign=plus-1-month-free"
    body["promo_campaign"] = {
        "promo_campaign_id": "plus-1-month-free",
        "is_coupon_from_query_param": False,
    }
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
        "Accept": "*/*",
        "Accept-Language": "en-IN,en;q=0.9",
        "Origin": "https://chatgpt.com",
        "Referer": referer,
        "User-Agent": _USER_AGENT,
        "sec-ch-ua": _SEC_CH_UA,
        "sec-ch-ua-mobile": _SEC_CH_UA_MOBILE,
        "sec-ch-ua-platform": _SEC_CH_UA_PLATFORM,
        "x-openai-target-path": "/backend-api/payments/checkout",
        "x-openai-target-route": "/backend-api/payments/checkout",
        "OAI-Language": "en-IN",
    }
    resp = await sess.post(
        _CHATGPT_CHECKOUT_URL, headers=headers, json=body, timeout=30, proxies=proxies,
    )
    if resp.status_code != 200:
        raise PayUpiError(f"checkout HTTP {resp.status_code}: {resp.text[:300]}")
    data = resp.json()
    needed = ("checkout_session_id", "publishable_key")
    miss = [key for key in needed if not data.get(key)]
    if miss:
        raise PayUpiError(f"checkout response missing {miss}: {data}")
    return data


async def _stripe_elements_session(
    sess: Any,
    *,
    session_id: str,
    publishable_key: str,
    stripe_js_id: str,
    amount: int,
    log: LogFn,
    proxies: dict[str, str] | None,
) -> dict[str, Any]:
    from ..pay_upi_http import (
        _STRIPE_ELEMENTS_URL, _STRIPE_VERSION, _USER_AGENT, PayUpiError,
    )
    from ..user_agent_profile import (
        SEC_CH_UA as _SEC_CH_UA,
        SEC_CH_UA_MOBILE as _SEC_CH_UA_MOBILE,
        SEC_CH_UA_PLATFORM as _SEC_CH_UA_PLATFORM,
    )

    params = {
        "client_betas[0]": "custom_checkout_server_updates_1",
        "client_betas[1]": "custom_checkout_manual_approval_1",
        "deferred_intent[mode]": "subscription",
        "deferred_intent[amount]": str(amount),
        "deferred_intent[currency]": "inr",
        "deferred_intent[setup_future_usage]": "off_session",
        "deferred_intent[payment_method_types][0]": "card",
        "deferred_intent[payment_method_types][1]": "link",
        "deferred_intent[payment_method_types][2]": "upi",
        "currency": "inr",
        "key": publishable_key,
        "_stripe_version": _STRIPE_VERSION,
        "elements_init_source": "custom_checkout",
        "referrer_host": "chatgpt.com",
        "stripe_js_id": stripe_js_id,
        "locale": "en",
        "type": "deferred_intent",
        "checkout_session_id": session_id,
    }
    headers = {
        "Accept": "application/json",
        "Origin": "https://js.stripe.com",
        "Referer": "https://js.stripe.com/",
        "User-Agent": _USER_AGENT,
        "sec-ch-ua": _SEC_CH_UA,
        "sec-ch-ua-mobile": _SEC_CH_UA_MOBILE,
        "sec-ch-ua-platform": _SEC_CH_UA_PLATFORM,
        "Accept-Language": "en-IN,en;q=0.9",
    }
    resp = await sess.get(
        _STRIPE_ELEMENTS_URL, headers=headers, params=params, timeout=30, proxies=proxies,
    )
    if resp.status_code != 200:
        raise PayUpiError(f"elements/sessions HTTP {resp.status_code}: {resp.text[:300]}")
    data = resp.json()
    if not data.get("session_id"):
        raise PayUpiError(f"elements/sessions missing session_id: keys={list(data)[:20]}")
    return data


async def _stripe_confirm_upi_qr(
    sess: Any,
    *,
    session_id: str,
    publishable_key: str,
    stripe_js_id: str,
    init_data: dict[str, Any],
    elements_data: dict[str, Any],
    profile: dict[str, Any],
    email: str,
    amount: int,
    variant: str,
    log: LogFn,
    token_config: Any | None,
    proxies: dict[str, str] | None,
) -> dict[str, Any]:
    from ..pay_upi_http import (
        _STRIPE_CONFIRM_URL, _STRIPE_VERSION, _USER_AGENT,
        _stripe_guid, _to_form,
    )
    from ..user_agent_profile import (
        SEC_CH_UA as _SEC_CH_UA,
        SEC_CH_UA_MOBILE as _SEC_CH_UA_MOBILE,
        SEC_CH_UA_PLATFORM as _SEC_CH_UA_PLATFORM,
    )

    elements_session_id = elements_data.get("session_id")
    elements_session_config_id = elements_data.get("config_id") or ""
    init_config_id = init_data.get("config_id") or ""
    ppage_id = init_data.get("id") or ""
    init_checksum = init_data["init_checksum"]

    if token_config is not None:
        from .. import stripe_token as _st

        tokens = _st.build_token_fields(ppage_id=ppage_id, config=token_config)
        js_checksum = tokens["js_checksum"]
        rv_timestamp = tokens["rv_timestamp"]
    else:
        js_checksum = None
        rv_timestamp = None

    client_attribution_metadata = {
        "checkout_config_id": init_config_id,
        "checkout_session_id": session_id,
        "client_session_id": stripe_js_id,
        "elements_session_config_id": elements_session_config_id,
        "elements_session_id": elements_session_id,
        "merchant_integration_additional_elements": [
            "expressCheckout", "payment", "address",
        ],
        "merchant_integration_source": "checkout",
        "merchant_integration_subtype": "payment-element",
        "merchant_integration_version": "custom",
        "payment_intent_creation_flow": "deferred",
        "payment_method_selection_flow": "merchant_specified",
    }
    pmd_client_attribution = dict(client_attribution_metadata)
    pmd_client_attribution["merchant_integration_source"] = "elements"
    pmd_client_attribution["merchant_integration_version"] = "2021"

    form = _to_form({
        "_stripe_version": _STRIPE_VERSION,
        "client_attribution_metadata": client_attribution_metadata,
        "elements_options_client": {
            "saved_payment_method": {"enable_redisplay": "auto", "enable_save": "auto"},
        },
        "elements_session_client": {
            "client_betas": [
                "custom_checkout_server_updates_1", "custom_checkout_manual_approval_1",
            ],
            "elements_init_source": "custom_checkout",
            "is_aggregation_expected": "false",
            "locale": "en",
            "referrer_host": "chatgpt.com",
            "session_id": elements_session_id,
            "stripe_js_id": stripe_js_id,
        },
        "expected_amount": amount,
        "expected_payment_method_type": "upi",
        "guid": _stripe_guid(),
        "init_checksum": init_checksum,
        "js_checksum": js_checksum,
        "rv_timestamp": rv_timestamp,
        "passive_captcha_ekey": None,
        "passive_captcha_token": None,
        "key": publishable_key,
        "muid": _stripe_guid(),
        "sid": _stripe_guid(),
        "payment_method_data": {
            "billing_details": {
                "address": {
                    "city": profile["city"],
                    "country": "IN",
                    "line1": profile["address_line1"],
                    "postal_code": profile["postal_code"],
                    "state": profile["state"],
                },
                "email": email,
                "name": profile["name"],
            },
            "client_attribution_metadata": pmd_client_attribution,
            "payment_user_agent": (
                "stripe.js/e5ebd5e1e6; stripe-js-v3/e5ebd5e1e6; "
                "payment-element; deferred-intent"
            ),
            "referrer": "https://chatgpt.com",
            "time_on_page": int(time.time() * 1000) % 100000,
            "type": "upi",
            "upi": _upi_payload_for_variant(variant),
        },
        "return_url": _stripe_return_url(session_id),
        "version": "e5ebd5e1e6",
    })
    headers = {
        "Content-Type": "application/x-www-form-urlencoded",
        "Accept": "application/json",
        "Origin": "https://js.stripe.com",
        "Referer": "https://js.stripe.com/",
        "User-Agent": _USER_AGENT,
        "sec-ch-ua": _SEC_CH_UA,
        "sec-ch-ua-mobile": _SEC_CH_UA_MOBILE,
        "sec-ch-ua-platform": _SEC_CH_UA_PLATFORM,
        "Accept-Language": "en-IN,en;q=0.9",
    }
    resp = await sess.post(
        _STRIPE_CONFIRM_URL.format(id=session_id),
        headers=headers, data=form, timeout=30, proxies=proxies,
    )
    try:
        data = resp.json()
    except Exception:
        data = {"_raw": (resp.text or "")[:1000]}
    return {
        "variant": variant,
        "http_status": resp.status_code,
        "ok": resp.status_code == 200,
        "keys": list(data)[:30] if isinstance(data, dict) else [],
        "error": _redact_error(data.get("error")) if isinstance(data, dict) and data.get("error") else None,
        "data": data if resp.status_code == 200 else None,
    }


async def _stripe_payment_page_refresh(
    sess: Any,
    *,
    session_id: str,
    publishable_key: str,
    stripe_js_id: str,
    elements_data: dict[str, Any],
    log: LogFn,
    proxies: dict[str, str] | None,
) -> dict[str, Any]:
    from ..pay_upi_http import (
        _STRIPE_PAGE_URL, _STRIPE_VERSION, _USER_AGENT, _to_form,
    )
    from ..user_agent_profile import (
        SEC_CH_UA as _SEC_CH_UA,
        SEC_CH_UA_MOBILE as _SEC_CH_UA_MOBILE,
        SEC_CH_UA_PLATFORM as _SEC_CH_UA_PLATFORM,
    )

    params = _to_form({
        "elements_session_client": {
            "client_betas": [
                "custom_checkout_server_updates_1", "custom_checkout_manual_approval_1",
            ],
            "elements_init_source": "custom_checkout",
            "referrer_host": "chatgpt.com",
            "stripe_js_id": stripe_js_id,
            "locale": "en",
            "is_aggregation_expected": "false",
            "session_id": elements_data.get("session_id") or "",
        },
        "elements_options_client": {
            "saved_payment_method": {"enable_save": "auto", "enable_redisplay": "auto"},
        },
        "key": publishable_key,
        "_stripe_version": _STRIPE_VERSION,
    })
    headers = {
        "Accept": "application/json",
        "Origin": "https://js.stripe.com",
        "Referer": "https://js.stripe.com/",
        "User-Agent": _USER_AGENT,
        "sec-ch-ua": _SEC_CH_UA,
        "sec-ch-ua-mobile": _SEC_CH_UA_MOBILE,
        "sec-ch-ua-platform": _SEC_CH_UA_PLATFORM,
        "Accept-Language": "en-IN,en;q=0.9",
    }
    resp = await sess.get(
        _STRIPE_PAGE_URL.format(id=session_id),
        headers=headers, params=params, timeout=30, proxies=proxies,
    )
    try:
        data = resp.json()
    except Exception:
        data = {"_raw": (resp.text or "")[:1000]}
    return {
        "http_status": resp.status_code,
        "ok": resp.status_code == 200,
        "keys": list(data)[:30] if isinstance(data, dict) else [],
        "error": _redact_error(data.get("error")) if isinstance(data, dict) and data.get("error") else None,
        "data": data if resp.status_code == 200 else None,
    }


async def _stripe_payment_page_refresh_retry(
    sess: Any,
    *,
    session_id: str,
    publishable_key: str,
    stripe_js_id: str,
    elements_data: dict[str, Any],
    log: LogFn,
    proxy_pool: list[str],
) -> dict[str, Any]:
    candidates = proxy_pool if proxy_pool else [None]
    last_attempt: dict[str, Any] | None = None
    for index, raw_proxy in enumerate(candidates, start=1):
        # proxy_pool nay là RAW templates → materialize concrete URL cho curl_cffi.
        proxy_url = _safe_materialize(raw_proxy)
        try:
            attempt = await _stripe_payment_page_refresh(
                sess,
                session_id=session_id,
                publishable_key=publishable_key,
                stripe_js_id=stripe_js_id,
                elements_data=elements_data,
                log=log,
                proxies=_proxy_dict(proxy_url),
            )
        except Exception as exc:  # noqa: BLE001
            attempt = {
                "http_status": None,
                "ok": False,
                "keys": [],
                "error_type": type(exc).__name__,
                "error": _sanitize_proxy(str(exc))[:300],
                "data": None,
            }
        attempt["proxy"] = _mask_proxy(raw_proxy)
        attempt["attempt"] = index
        last_attempt = attempt
        if attempt.get("ok"):
            return attempt
    return last_attempt or {
        "http_status": None,
        "ok": False,
        "keys": [],
        "error_type": "NoRefreshAttempt",
        "error": "no proxy candidates available",
        "data": None,
    }


async def _download_qr_image(
    sess: Any,
    *,
    url: str,
    out_path: Path,
    proxies: dict[str, str] | None,
) -> dict[str, Any]:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        resp = await sess.get(url, timeout=30, proxies=proxies)
    except Exception as exc:  # noqa: BLE001
        return {
            "downloaded": False,
            "error_type": type(exc).__name__,
            "error": _sanitize_proxy(str(exc))[:300],
        }
    if resp.status_code != 200:
        return {"downloaded": False, "status": resp.status_code}
    content_type = str(resp.headers.get("content-type") or "").lower()
    content = resp.content
    looks_like_html = "text/html" in content_type or content.lstrip().lower().startswith(b"<html")
    if looks_like_html:
        html_path = out_path.with_suffix(".html")
        html_path.write_bytes(content)
        html_text = content.decode("utf-8", errors="replace")
        upi_uri = _extract_hosted_instruction_upi_uri(html_text)
        if not upi_uri:
            return {
                "downloaded": False,
                "rendered": False,
                "reason": "hosted instructions HTML did not contain mobile_auth_url",
                "html_path": str(html_path),
            }
        _render_qr_png(upi_uri, out_path)
        result = {
            "downloaded": False,
            "rendered": True,
            "path": str(out_path),
            "source": "hosted_instructions_html",
            "html_path": str(html_path),
        }
        if out_path.exists():
            result["bytes"] = out_path.stat().st_size
        return result

    out_path.write_bytes(content)
    return {
        "downloaded": True,
        "rendered": True,
        "path": str(out_path),
        "bytes": len(content),
    }


async def _chatgpt_approve_checkout(
    sess: Any,
    *,
    access_token: str,
    session_id: str,
    log: LogFn,
    proxies: dict[str, str] | None,
) -> dict[str, Any]:
    from ..pay_upi_http import _CHATGPT_APPROVE_URL, _USER_AGENT
    from ..user_agent_profile import (
        SEC_CH_UA as _SEC_CH_UA,
        SEC_CH_UA_MOBILE as _SEC_CH_UA_MOBILE,
        SEC_CH_UA_PLATFORM as _SEC_CH_UA_PLATFORM,
    )

    body = {"checkout_session_id": session_id, "processor_entity": "openai_llc"}
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
        "Accept": "*/*",
        "Accept-Language": "en-IN,en;q=0.9",
        "Origin": "https://chatgpt.com",
        "Referer": f"https://chatgpt.com/checkout/openai_llc/{session_id}",
        "User-Agent": _USER_AGENT,
        "sec-ch-ua": _SEC_CH_UA,
        "sec-ch-ua-mobile": _SEC_CH_UA_MOBILE,
        "sec-ch-ua-platform": _SEC_CH_UA_PLATFORM,
        "x-openai-target-path": "/backend-api/payments/checkout/approve",
        "x-openai-target-route": "/backend-api/payments/checkout/approve",
        "OAI-Language": "en-IN",
    }
    resp = await sess.post(
        _CHATGPT_APPROVE_URL, headers=headers, json=body, timeout=30, proxies=proxies,
    )
    try:
        data = resp.json()
    except Exception:
        data = {"_raw": (resp.text or "")[:1000]}
    result = data.get("result") if isinstance(data, dict) else None
    return {
        "http_status": resp.status_code,
        "ok": resp.status_code == 200 and result == "approved",
        "result": result,
        "keys": list(data)[:30] if isinstance(data, dict) else [],
        "data": data if resp.status_code == 200 else None,
    }


def _is_backend_exception(attempt: dict[str, Any]) -> bool:
    return attempt.get("http_status") == 200 and attempt.get("result") == "exception"


# Token (substring, lowercase) nhận diện lỗi transport/proxy mà curl ném exception
# (→ http_status=None) và SID/IP mới có thể fix: SSL/proxy/connection/timeout/dns.
# KHÔNG match code-bug (KeyError/ValueError…) hay HTTP/redirect error → tránh
# re-login spam cho lỗi không phải IP.
_CONNECTION_ERROR_TOKENS: tuple[str, ...] = (
    "ssl", "proxy", "conn", "timeout", "curl", "dns", "resolve", "network", "tunnel",
)


def _is_connection_error(error_type: str | None) -> bool:
    """True ⟺ ``error_type`` là lỗi transport/proxy (SID/IP chết) — rotate SID +
    re-login + IP mới có thể fix. Loại trừ code-bug & HTTP-level error."""
    if not error_type:
        return False
    lowered = error_type.lower()
    return any(token in lowered for token in _CONNECTION_ERROR_TOKENS)


def _advance_batch(proxy_virtual_attempt: int) -> int:
    """Jump tới đầu batch kế → attempt sau materialize SID/IP MỚI (rotate IP),
    không đốt retry trên 1 SID chết. No-op nếu đã ở cuối batch."""
    current_batch = (proxy_virtual_attempt - 1) // APPROVE_PROXY_BATCH
    position_in_batch = proxy_virtual_attempt - current_batch * APPROVE_PROXY_BATCH
    if position_in_batch < APPROVE_PROXY_BATCH:
        return (current_batch + 1) * APPROVE_PROXY_BATCH
    return proxy_virtual_attempt


def _is_retryable_reject(attempt: dict[str, Any]) -> bool:
    """Attempt thuộc loại 'IP/edge/proxy reject' mà re-login/SID + IP mới có thể fix.

    = Stripe ``result=="blocked"`` (risk reject) HOẶC ``http_status in (403, 429)``
    (Cloudflare/edge chặn IP/rate-limit) HOẶC transport/proxy error (``http_status
    is None`` + ``error_type`` SSL/proxy/connection/timeout — SID/IP chết). KHÔNG gồm:
      - backend ``result=="exception"`` (http 200) — server hiccup, không phải IP;
      - exception code-bug (KeyError…) / http khác (500…) — không phải tín hiệu đổi IP;
      - approved.
    """
    if attempt.get("result") == "blocked":
        return True
    if attempt.get("http_status") in (403, 429):
        return True
    if attempt.get("http_status") is None and _is_connection_error(attempt.get("error_type")):
        return True
    return False


def _should_retry_cycle(approve_attempts: list[dict[str, Any]], cycle: int) -> bool:
    """True ⟺ cycle này có >=1 approve attempt VÀ TẤT CẢ là IP/edge/proxy reject
    (blocked | http 403/429 | transport SSL/proxy/connection) → re-login +
    checkout/billing/IP mới có thể giúp.

    Bất kỳ attempt approved/backend-exception/code-bug/http-khác → False (không
    retry — tránh re-login spam khi lỗi không phải IP). Pure function → truth table.
    """
    this_cycle = [a for a in approve_attempts if a.get("cycle") == cycle]
    return bool(this_cycle) and all(_is_retryable_reject(a) for a in this_cycle)


# ─────────────────────────────────────────────────────────────────────
# Public entry point
# ─────────────────────────────────────────────────────────────────────


@dataclass
class _CycleResult:
    """Kết quả 1 outer-cycle của ``_run_one_cycle``.

    Boundary hoist-vs-reset tường minh: thứ cần tích luỹ cross-cycle (attempts,
    backend_exception_count, fatal_approve_error) được outer cộng dồn; thứ reset
    mỗi cycle (amount/qr/token...) trả qua đây, outer chỉ dùng giá trị cycle cuối.
    """

    login_ok: bool = False
    login_error: str | None = None
    # Terminal non-login, non-approve (vd no-free-offer) — KHÔNG retry.
    early_error: str | None = None
    final_confirmed: bool = False
    final_approved: bool = False
    fatal_approve_error: str | None = None
    backend_exception_count: int = 0
    amount: int = 0
    return_url: str = ""
    session_id: str = ""
    qr_path: str | None = None
    qr_source: str | None = None
    qr_reason: str | None = None
    qr_image_url: str | None = None
    upi_uri: str | None = None
    qr_expires_at: int | None = None
    access_token: str | None = None
    session_data: dict[str, Any] | None = None


async def _run_one_cycle(
    *,
    cycle: int,
    email: str,
    password: str,
    secret: str | None,
    proxy_pool: list[str],
    approve_retries: int,
    qr_out_path: Path,
    login_proxy: str | None,
    use_cache: bool,
    masked_email: str,
    _safe_log: LogFn,
    confirm_attempts: list[dict[str, Any]],
    approve_attempts: list[dict[str, Any]],
    page_refresh_attempts: list[dict[str, Any]],
) -> _CycleResult:
    """Chạy trọn 1 outer-cycle: login → checkout → confirm → approve → QR render.

    Reset-mỗi-cycle (token/checkout/qr/amount/login...) = local ở đây; accumulate
    (3 list attempts) = param dùng chung, append + tag ``cycle``. Trả _CycleResult
    để outer ``run_upi_qr_probe`` quyết định retry + build UpiQrResult cuối. KHÔNG
    raise, KHÔNG dựng UpiQrResult — outer làm việc đó.
    """
    # Steps 2-5 dùng login_proxy của cycle này (concrete URL đã probe — cùng IP
    # login Step1, F-A). proxy_pool = RAW templates (lazy-materialize ở approve).
    first_proxy = login_proxy

    # Lazy import → chỉ khi job thật sự chạy.
    from curl_cffi.requests import AsyncSession
    from .. import stripe_token as _st
    from ..pay_upi_http import _stripe_init
    from ..random_profile import random_india_profile
    from ..session_phase import SessionError, get_session_pure_request

    # ─────────────────────────────────────────────────────────────────
    # Step 1 — login với retry. SessionError dạng "WARNING_BANNER" /
    # "no accessToken" / "session-token cookie" / "callback URL" là transient
    # (Cloudflare/proxy/server flaky, callback set-cookie chậm) → retry tối đa
    # 3 lần (initial + 2 retry). Lỗi vĩnh viễn (wrong password, MFA fail,
    # no mail provider) raise ngay không retry — tránh login spam → lockout.
    # DIRECT: no proxy để giảm captcha trên ChatGPT.
    # ─────────────────────────────────────────────────────────────────
    LOGIN_MAX_ATTEMPTS = 3
    LOGIN_RETRY_DELAY = 3.0
    NON_RETRYABLE_PATTERNS = (
        "password verify failed",
        "mfa verify failed",
        "no mail_provider available",
        "no secret provided",
        "yêu cầu 2fa nhưng không có",
        "otp polling returned empty",
        "passwordless otp login but no mail_provider",
    )

    def _is_login_error_retryable(exc_msg: str) -> bool:
        lower = exc_msg.lower()
        return not any(pat in lower for pat in NON_RETRYABLE_PATTERNS)

    _safe_log(_fmt_step("1/6", "login", "start", "pure-HTTP request_phase"))
    session_data: dict[str, Any] | None = None
    last_login_error: str | None = None
    for login_attempt in range(1, LOGIN_MAX_ATTEMPTS + 1):
        try:
            session_data = await get_session_pure_request(
                email=email,
                password=password,
                secret=secret,
                proxy=login_proxy,  # qua proxy live đã probe (F-A); None = direct
                log=_safe_log,
            )
            if login_attempt > 1:
                _safe_log(
                    f"[upi-qr] login OK ở attempt {login_attempt}/{LOGIN_MAX_ATTEMPTS}"
                )
            break
        except SessionError as exc:
            last_login_error = str(exc)
            retryable = _is_login_error_retryable(last_login_error)
            if not retryable:
                _safe_log(
                    f"[upi-qr] login fail (non-retryable): {last_login_error[:200]}"
                )
                break
            if login_attempt >= LOGIN_MAX_ATTEMPTS:
                _safe_log(
                    f"[upi-qr] login fail after {LOGIN_MAX_ATTEMPTS} attempts: "
                    f"{last_login_error[:200]}"
                )
                break
            _safe_log(
                f"[upi-qr] login transient error "
                f"(attempt {login_attempt}/{LOGIN_MAX_ATTEMPTS}): "
                f"{last_login_error[:140]} — retry sau {LOGIN_RETRY_DELAY:g}s..."
            )
            await asyncio.sleep(LOGIN_RETRY_DELAY)

    if session_data is None:
        _safe_log(_fmt_step("1/6", "login", "fail", last_login_error or "unknown"))
        # login_ok=False → outer quyết định: cycle 1 return login-fail, cycle>1 break.
        # Sanitize ở outer (proxy URL có thể nhúng trong SessionError str).
        return _CycleResult(
            login_ok=False,
            login_error=f"login fail: {last_login_error or 'unknown'}",
        )

    access_token = session_data.get("accessToken")
    if not isinstance(access_token, str) or not access_token:
        _safe_log(_fmt_step("1/6", "login", "fail", "không có accessToken trong response"))
        return _CycleResult(
            login_ok=False,
            login_error="login OK nhưng không có accessToken",
        )
    user_email = (session_data.get("user") or {}).get("email") or masked_email
    _safe_log(_fmt_step("1/6", "login", "ok", f"user={user_email}"))

    stripe_js_id = str(uuid.uuid4())
    # 3 list attempts là PARAM dùng chung (accumulate cross-cycle) — KHÔNG re-init.
    backend_exception_count = 0
    consecutive_backend_exception = 0  # reset mỗi cycle (counter throttle, local)
    fatal_approve_error: str | None = None
    amount = 0
    return_url = ""
    session_id = ""
    qr_image_url: str | None = None
    upi_uri: str | None = None
    qr_expires_at: int | None = None

    async with AsyncSession(impersonate=_IMPERSONATE) as sess:
        # Step 2 — checkout creation (DIRECT - chatgpt API).
        checkout = await _create_chatgpt_checkout(
            sess, access_token=access_token, log=_silent,
            proxies=_proxy_dict(first_proxy if PROXY_FROM_STEP <= 2 else None),
        )
        session_id = checkout["checkout_session_id"]
        return_url = _stripe_return_url(session_id)
        publishable_key = checkout["publishable_key"]
        _safe_log(_fmt_step("2/6", "checkout", "ok",
                            f"cs={_short(session_id, 14)}  ui={checkout.get('checkout_ui_mode') or '-'}"))

        # Step 3 — Stripe init.
        init_data = await _stripe_init(
            sess,
            session_id=session_id,
            publishable_key=publishable_key,
            stripe_js_id=stripe_js_id,
            log=_silent,
            proxies=_proxy_for_step(first_proxy, from_step=PROXY_FROM_STEP, step=3),
        )
        amount = _extract_amount(init_data)
        _safe_log(_fmt_step("3/6", "init", "ok",
                            f"amount={amount}  ppage={_short(init_data.get('id') or '', 12)}"))
        if PROMO and amount > 0:
            _safe_log(_fmt_step("upi", "no free offer", "fail",
                                f"amount={amount} (promo bật nhưng > 0)"))
            # Terminal, KHÔNG retry (không phải all-blocked) → early_error.
            return _CycleResult(
                login_ok=True,
                early_error="no free offer (promo enabled but amount > 0)",
                amount=amount, return_url=return_url, session_id=session_id,
                access_token=access_token, session_data=session_data,
            )

        # Step 4 — elements/sessions.
        elements_data = await _stripe_elements_session(
            sess,
            session_id=session_id,
            publishable_key=publishable_key,
            stripe_js_id=stripe_js_id,
            amount=amount,
            log=_silent,
            proxies=_proxy_for_step(first_proxy, from_step=PROXY_FROM_STEP, step=4),
        )
        _safe_log(_fmt_step("4/6", "elements", "ok",
                            f"session={_short(elements_data.get('session_id') or '', 14)}"))

        # Step 5a — extract Stripe token config (best-effort).
        token_config = None
        try:
            token_config = await _st.extract_config_live(
                sess, log=_silent, use_cache=use_cache,
                fallback_dir=Path(__file__).resolve().parents[1]
                / "runtime" / "cache" / "stripe_bundles_default",
                proxies=None,
            )
            _safe_log(_fmt_step("5a", "token-config", "ok",
                                f"shift={token_config.shift}  rv={_short(token_config.rv, 8)}"))
        except _st.StripeTokenExtractError as exc:
            _safe_log(_fmt_step("5a", "token-config", "warn", f"extract fail: {str(exc)[:120]}"))

        # Step 5b — confirm variants.
        profile = random_india_profile()
        final_confirmed = False    # ít nhất 1 variant confirm OK
        final_approved = False     # approve trả result=approved trong loop
        for variant in CONFIRM_VARIANTS:
            attempt = await _stripe_confirm_upi_qr(
                sess,
                session_id=session_id,
                publishable_key=publishable_key,
                stripe_js_id=stripe_js_id,
                init_data=init_data,
                elements_data=elements_data,
                profile=profile,
                email=email,
                amount=amount,
                variant=variant,
                log=_silent,
                token_config=token_config,
                proxies=_proxy_for_step(first_proxy, from_step=PROXY_FROM_STEP, step=5),
            )
            attempt["cycle"] = cycle
            confirm_attempts.append(attempt)
            confirm_status = "ok" if attempt.get("ok") else "fail"
            confirm_detail = f"variant={variant}  http={attempt.get('http_status')}"
            err = attempt.get("error")
            if err and isinstance(err, dict):
                code = err.get("code") or err.get("type") or ""
                if code:
                    confirm_detail += f"  err={code}"
            _safe_log(_fmt_step("5b", "confirm", confirm_status, confirm_detail))
            if not attempt.get("ok"):
                continue
            final_confirmed = True

            # Confirm OK → refresh + approve loop.
            refresh_attempt = await _stripe_payment_page_refresh_retry(
                sess,
                session_id=session_id,
                publishable_key=publishable_key,
                stripe_js_id=stripe_js_id,
                elements_data=elements_data,
                log=_silent,
                proxy_pool=proxy_pool if PROXY_FROM_STEP <= 5 else [],
            )
            refresh_attempt["cycle"] = cycle
            page_refresh_attempts.append(refresh_attempt)
            _safe_log(_fmt_step(
                "5c", "page-refresh",
                "ok" if refresh_attempt.get("ok") else "fail",
                f"http={refresh_attempt.get('http_status')}  proxy={refresh_attempt.get('proxy')}",
            ))

            _safe_log(_fmt_step("6/6", "approve loop", "start",
                                f"retries={approve_retries}  delay={APPROVE_DELAY:g}s  batch={APPROVE_PROXY_BATCH}"))

            approved = False
            approve_started = monotonic()
            # Virtual attempt counter dành riêng cho proxy selection (tách
            # khỏi approve_index). Mỗi attempt += 1; khi gặp backend_exception
            # ta advance qua hết phần còn lại của batch hiện tại để skip sang
            # proxy kế ngay — tránh "đốt" threshold cho 1 proxy đang bị
            # throttle. Indexing vẫn dùng `_proxy_url_for_retry` để giữ
            # contract: floor((va-1)/batch) % len(pool).
            proxy_virtual_attempt = 0
            _proxy_advance_enabled = (
                PROXY_FROM_STEP <= 6
                and APPROVE_PROXY_BATCH > 1
                and len(proxy_pool) > 1
            )
            # SID rotation cho lỗi transport/proxy (SSLError…): KHÔNG cần pool>1 vì
            # jump batch kế luôn materialize SID/IP mới từ cùng template {SID} —
            # đủ để né 1 SID/IP chết dù chỉ có 1 proxy.
            _sid_rotate_enabled = (
                PROXY_FROM_STEP <= 6
                and APPROVE_PROXY_BATCH > 1
                and bool(proxy_pool)
            )
            # Cache materialized URL theo batch-index (F-O): sticky SID/IP trong 1
            # batch, SID/IP tươi sang batch mới. Key = batch_idx (KHÔNG position==0
            # → survive khi proxy_virtual_attempt jump non-monotonic ở advance).
            _approve_mat_cache: dict[int, str | None] = {}
            for approve_index in range(1, approve_retries + 1):
                proxy_virtual_attempt += 1
                raw_approve_proxy = _proxy_url_for_retry(
                    proxy_pool,
                    from_step=PROXY_FROM_STEP,
                    step=6,
                    attempt=proxy_virtual_attempt,
                    per_proxy_attempts=APPROVE_PROXY_BATCH,
                )
                batch_idx = (proxy_virtual_attempt - 1) // APPROVE_PROXY_BATCH
                if batch_idx not in _approve_mat_cache:
                    _approve_mat_cache[batch_idx] = _safe_materialize(raw_approve_proxy)
                approve_proxy = _approve_mat_cache[batch_idx]  # concrete URL (no {SID})
                try:
                    approve_attempt = await _chatgpt_approve_checkout(
                        sess,
                        access_token=access_token,
                        session_id=session_id,
                        log=_silent,
                        proxies=_proxy_dict(approve_proxy),
                    )
                except Exception as exc:  # noqa: BLE001
                    approve_attempt = {
                        "http_status": None,
                        "ok": False,
                        "result": None,
                        "keys": [],
                        "error_type": type(exc).__name__,
                        "error": _sanitize_proxy(str(exc))[:300],
                        "data": None,
                    }
                approve_attempt["variant"] = variant
                approve_attempt["attempt"] = approve_index
                approve_attempt["proxy"] = _mask_proxy(approve_proxy)
                approve_attempt["cycle"] = cycle
                approve_attempts.append(approve_attempt)
                _safe_log(_fmt_attempt(
                    idx=approve_index, total=approve_retries,
                    http_status=approve_attempt.get("http_status"),
                    result=approve_attempt.get("result") or approve_attempt.get("error_type"),
                    proxy_mask=_mask_proxy(approve_proxy),
                ))
                if approve_attempt.get("ok"):
                    approved = True
                    break
                if _is_backend_exception(approve_attempt):
                    backend_exception_count += 1
                    consecutive_backend_exception += 1
                    if (
                        APPROVE_BACKEND_EXCEPTION_CONSECUTIVE > 0
                        and consecutive_backend_exception
                        >= APPROVE_BACKEND_EXCEPTION_CONSECUTIVE
                    ):
                        fatal_approve_error = (
                            f"approve consecutive backend_exception threshold "
                            f"({consecutive_backend_exception}/"
                            f"{APPROVE_BACKEND_EXCEPTION_CONSECUTIVE}) "
                            f"total_exceptions={backend_exception_count}"
                        )
                        _safe_log(_fmt_step("6/6", "approve", "fail",
                                            f"consec be_excpt {consecutive_backend_exception}/{APPROVE_BACKEND_EXCEPTION_CONSECUTIVE}"))
                        break
                    # Advance proxy ngay khi gặp backend_exception: nếu vẫn
                    # còn trong batch hiện tại, jump tới đầu batch kế. Lần
                    # sau += 1 sẽ trỏ vào proxy mới. Giúp tránh đốt threshold
                    # cho 1 proxy đang bị Stripe throttle.
                    if _proxy_advance_enabled:
                        proxy_virtual_attempt = _advance_batch(proxy_virtual_attempt)
                elif _is_connection_error(approve_attempt.get("error_type")):
                    # SSL/proxy/connection fail = SID/IP chết → rotate SID NGAY
                    # (jump batch kế) để retry sau dùng IP mới thay vì đốt hết
                    # retry trên 1 SID chết. Reset chuỗi backend_exception (lỗi
                    # transport, không phải server hiccup).
                    if _sid_rotate_enabled:
                        proxy_virtual_attempt = _advance_batch(proxy_virtual_attempt)
                    consecutive_backend_exception = 0
                else:
                    # Reset chuỗi consecutive khi gặp result không-exception
                    # (server không stuck) — log gọn 1 dòng nếu reset thật sự xảy ra.
                    if consecutive_backend_exception > 0:
                        _safe_log(_fmt_step("6/6", "approve", "info",
                                            f"reset consec be_excpt ({consecutive_backend_exception} → 0)"))
                        consecutive_backend_exception = 0
                if approve_index < approve_retries:
                    await asyncio.sleep(APPROVE_DELAY)

            approve_elapsed = monotonic() - approve_started
            if approved:
                final_approved = True
                _safe_log(_fmt_step("6/6", "approve", "ok",
                                    f"approved at {approve_index}/{approve_retries}  ({approve_elapsed:.1f}s)"))
            elif not fatal_approve_error:
                _safe_log(_fmt_step("6/6", "approve", "fail",
                                    f"không approved sau {approve_retries} attempts ({approve_elapsed:.1f}s)"))

            if not fatal_approve_error and (approved or approve_attempts):
                refresh2 = await _stripe_payment_page_refresh_retry(
                    sess,
                    session_id=session_id,
                    publishable_key=publishable_key,
                    stripe_js_id=stripe_js_id,
                    elements_data=elements_data,
                    log=_silent,
                    proxy_pool=proxy_pool if PROXY_FROM_STEP <= 5 else [],
                )
                refresh2["cycle"] = cycle
                page_refresh_attempts.append(refresh2)
                _safe_log(_fmt_step(
                    "5c", "page-refresh", "ok" if refresh2.get("ok") else "fail",
                    f"http={refresh2.get('http_status')}  proxy={refresh2.get('proxy')}",
                ))
            break  # variant đầu tiên confirm OK → dừng vòng variants.

        # Aggregate matches từ response của CYCLE NÀY (kể cả khi approve fail — QR
        # có thể đã có từ confirm response để user scan thủ công). 3 list attempts
        # dùng chung cross-cycle → PHẢI filter cycle hiện tại, nếu không cycle 2+
        # sẽ bắt QR/cs_live của cycle trước (đã chết) trong khi checkout_session/
        # token cuối là cycle này → QR↔session mismatch.
        checkout_local = checkout  # cycle-local — đã tính ở Step 2 cycle này
        matches: list[dict[str, Any]] = []
        matches.extend(_find_matches(checkout_local, source="chatgpt_checkout"))
        matches.extend(_find_matches(init_data, source="stripe_init"))
        matches.extend(_find_matches(elements_data, source="stripe_elements"))
        for attempt in confirm_attempts:
            if attempt.get("cycle") == cycle and attempt.get("data") is not None:
                matches.extend(_find_matches(attempt["data"], source=f"confirm:{attempt['variant']}"))
        for attempt in approve_attempts:
            if attempt.get("cycle") == cycle and attempt.get("data") is not None:
                matches.extend(_find_matches(attempt["data"], source=f"approve:{attempt['variant']}"))
        for index, attempt in enumerate(page_refresh_attempts, start=1):
            if attempt.get("cycle") == cycle and attempt.get("data") is not None:
                matches.extend(_find_matches(attempt["data"], source=f"payment_page_refresh:{index}"))
        upi_uri = _find_upi_uri(matches)
        qr_image_url = _find_qr_image_url(matches)
        qr_expires_at = _find_qr_expires_at(matches)

        # QR rendering (download Stripe image hoặc render từ upi:// URI).
        qr_path: str | None = None
        qr_source: str | None = None
        qr_reason: str | None = None
        if qr_image_url:
            extension = ".svg" if qr_image_url.lower().endswith(".svg") else ".png"
            target = qr_out_path.with_suffix(extension)
            qr_dl = await _download_qr_image(
                sess, url=qr_image_url, out_path=target,
                proxies=_proxy_for_step(first_proxy, from_step=PROXY_FROM_STEP, step=5),
            )
            if qr_dl.get("rendered") and qr_dl.get("path"):
                qr_path = qr_dl["path"]
                qr_source = qr_dl.get("source") or "stripe_image"
            else:
                qr_reason = qr_dl.get("reason") or qr_dl.get("error") or "stripe image download fail"
        elif upi_uri:
            try:
                _render_qr_png(upi_uri, qr_out_path)
                qr_path = str(qr_out_path)
                qr_source = "upi_uri"
            except Exception as exc:  # noqa: BLE001
                qr_reason = f"qrcode render fail: {type(exc).__name__}: {exc}"
        else:
            qr_reason = "no upi:// URI or QR image URL found in any response"

        # QR final log + final summary
        if qr_path:
            qr_detail = _fmt_kv(
                ("source", qr_source),
                ("expires_at", qr_expires_at),
            )
            _safe_log(_fmt_step("qr", "saved", "ok", qr_detail))
        else:
            _safe_log(_fmt_step("qr", "saved", "fail", qr_reason or "unknown"))

    # Trả per-cycle output cho outer. Error-determination + UpiQrResult dựng ở
    # outer (dùng cycle cuối). access_token/session_data của cycle cuối = đúng
    # IP/token sau re-login.
    return _CycleResult(
        login_ok=True,
        final_confirmed=final_confirmed,
        final_approved=final_approved,
        fatal_approve_error=fatal_approve_error,
        backend_exception_count=backend_exception_count,
        amount=amount,
        return_url=return_url,
        session_id=session_id,
        qr_path=qr_path,
        qr_source=qr_source,
        qr_reason=qr_reason,
        qr_image_url=qr_image_url,
        upi_uri=upi_uri,
        qr_expires_at=qr_expires_at,
        access_token=access_token,
        session_data=session_data,
    )


async def run_upi_qr_probe(
    *,
    email: str,
    password: str,
    secret: str | None,
    proxy_pool: list[str],
    approve_retries: int,
    qr_out_path: Path,
    log: LogFn,
    login_proxy: str | None = None,
    max_outer_cycles: int = 1,
    acquire_login_proxy: Callable[[], Awaitable[tuple[str | None, str | None]]] | None = None,
    job_timeout: float | None = None,
    db_path: str | None = None,  # noqa: ARG001 — proxy pool truyền trực tiếp
) -> UpiQrResult:
    """Login + checkout + confirm UPI + approve loop → save QR PNG.

    Outer-cycle loop (Approach B): mỗi cycle gọi ``_run_one_cycle`` (re-login +
    checkout/billing/token mới). Khi cycle vừa rồi **toàn approve result=blocked**
    (Stripe reject) VÀ còn budget → retry cycle kế với context mới, tối đa
    ``max_outer_cycles`` (clamp [1,5]). ``max_outer_cycles=1`` = behavior cũ 100%.

    Args:
        email/password/secret: ChatGPT credentials. ``secret`` = TOTP secret nếu
            account có 2FA.
        proxy_pool: list proxy URL (đã normalize) để xoay vòng. Empty = direct.
        approve_retries: số lần retry approve (>=1).
        qr_out_path: PNG file path để lưu QR (sẽ tự tạo parent dir).
        log: callable(str) — mỗi dòng log gọi callback này.
        max_outer_cycles: số cycle re-login tối đa khi all-blocked (clamp [1,5]).
        acquire_login_proxy: callback best-effort xoay proxy login cho cycle 2+.
            None → giữ proxy cũ (vẫn retry với billing+token mới).
        job_timeout: tổng budget (giây) đã scale ở caller (= base × max_cycles);
            dùng budget-guard per-cycle, None = không guard.

    Returns:
        UpiQrResult — luôn trả (kể cả khi fail), KHÔNG raise. Caller check
        ``result.ok`` để biết success.
    """
    if approve_retries < 1:
        raise UpiQrError(f"approve_retries phải >= 1, got {approve_retries}")
    # RT C14 — runtime clamp [1,5] (backstop ngoài Pydantic/manager).
    max_outer_cycles = max(1, min(5, int(max_outer_cycles)))

    started = monotonic()
    masked_email = _mask_email(email)
    # Mask table MUTABLE — proxy xoay ở cycle 2+ được register thêm để _safe_log
    # mask được (RT C2 — chống leak creds proxy cycle mới ra UI log).
    _proxy_masks: list[tuple[str, str]] = []

    def _register_proxy_mask(url: str | None) -> None:
        if url and all(raw != url for raw, _ in _proxy_masks):
            _proxy_masks.append((url, _mask_proxy(url)))

    for _p in proxy_pool:
        _register_proxy_mask(_p)
    _register_proxy_mask(login_proxy)

    def _safe_log(msg: str) -> None:
        # Mask email + mọi proxy đã register trước khi log (không leak credential).
        safe = msg.replace(email, masked_email)
        for raw, masked in _proxy_masks:
            if raw:
                safe = safe.replace(raw, masked)
        log(safe)

    _safe_log(_fmt_step("upi", "account", "info",
                        f"{masked_email}  proxy_pool={len(proxy_pool)}"))
    _safe_log(_fmt_step("upi", "config", "info", _fmt_kv(
        ("approve_retries", approve_retries),
        ("delay", f"{APPROVE_DELAY:g}s"),
        ("batch", APPROVE_PROXY_BATCH),
        ("be_consec", APPROVE_BACKEND_EXCEPTION_CONSECUTIVE
                      if APPROVE_BACKEND_EXCEPTION_CONSECUTIVE > 0 else "off"),
        ("variants", ",".join(CONFIRM_VARIANTS)),
        ("max_cycles", max_outer_cycles),
    )))

    # Accumulate cross-cycle (3 list attempts + counts + sticky fatal).
    confirm_attempts: list[dict[str, Any]] = []
    approve_attempts: list[dict[str, Any]] = []
    page_refresh_attempts: list[dict[str, Any]] = []
    backend_exception_count = 0
    fatal_approve_error: str | None = None
    cycle_used = 1
    current_login_proxy = login_proxy
    last: _CycleResult | None = None
    # Auth artifacts của cycle CUỐI login OK (token export + entitlement replay).
    # cs_live/QR cycle trước đã chết (RT C9) nhưng access_token = token account,
    # độc lập cs_live → vẫn export được dù cycle sau login fail. (proxy đi kèm để
    # giữ đúng IP minted token, RT C3.)
    last_good_token: str | None = None
    last_good_session: dict[str, Any] | None = None
    last_good_proxy: str | None = None

    for cycle in range(1, max_outer_cycles + 1):
        if cycle > 1:
            # Budget guard (RT C4 + Validation Q1): job_timeout = base × max_cycles
            # (scaled ở manager). per_cycle ~ base. Nếu thời gian còn < 1 cycle →
            # skip để tránh wait_for cancel giữa chừng (mất token export/QR).
            if job_timeout:
                per_cycle = job_timeout / max_outer_cycles
                if (job_timeout - (monotonic() - started)) < per_cycle:
                    _safe_log(_fmt_step(
                        f"cycle {cycle}", "retry", "skip",
                        f"hết time budget ({monotonic() - started:.0f}s/{job_timeout:.0f}s)"))
                    break
            # Proxy rotation = BEST-EFFORT (Validation Q3): vẫn retry kể cả khi
            # không xoay được IP — cycle vẫn đổi billing+token+cs_live mới.
            if acquire_login_proxy is not None:
                try:
                    new_proxy, _ = await acquire_login_proxy()
                    if new_proxy and new_proxy != current_login_proxy:
                        current_login_proxy = new_proxy
                        _register_proxy_mask(current_login_proxy)  # RT C2
                    else:
                        _safe_log(_fmt_step(
                            f"cycle {cycle}", "proxy", "warn",
                            "proxy mới trùng/empty — retry cùng IP (billing+token mới)"))
                except Exception as exc:  # noqa: BLE001
                    _safe_log(_fmt_step(
                        f"cycle {cycle}", "proxy", "warn",
                        f"re-acquire fail: {type(exc).__name__} — retry cùng IP"))
            else:
                _safe_log(_fmt_step(
                    f"cycle {cycle}", "proxy", "info",
                    "login_via_proxy off — retry cùng IP (billing+token mới)"))
            _safe_log(_fmt_step(
                f"cycle {cycle}/{max_outer_cycles}", "retry", "start",
                "all-blocked → re-login + new checkout"))
            await asyncio.sleep(INTER_CYCLE_COOLDOWN)  # RT C11 — phá burst signature

        # Set SAU budget-guard/cooldown: cycle bị skip (hết budget) KHÔNG bump
        # count (Phase 6 budget-guard: skip → cycle_count giữ giá trị cycle trước).
        cycle_used = cycle
        last = await _run_one_cycle(
            cycle=cycle,
            email=email,
            password=password,
            secret=secret,
            proxy_pool=proxy_pool,
            approve_retries=approve_retries,
            qr_out_path=qr_out_path,
            login_proxy=current_login_proxy,
            use_cache=(cycle == 1),  # cycle>1 force re-extract token-config
            masked_email=masked_email,
            _safe_log=_safe_log,
            confirm_attempts=confirm_attempts,
            approve_attempts=approve_attempts,
            page_refresh_attempts=page_refresh_attempts,
        )
        backend_exception_count += last.backend_exception_count
        if last.fatal_approve_error:
            fatal_approve_error = last.fatal_approve_error
        if last.login_ok and last.access_token:
            # Giữ token cycle này cho export (kể cả khi cycle sau login fail).
            last_good_token = last.access_token
            last_good_session = last.session_data
            last_good_proxy = current_login_proxy

        if not last.login_ok:
            # RT C9: cycle 1 login fail → return login-fail (như cũ). cycle>1
            # login fail → break, dùng `last` cycle này cho checkout/QR (cs_live
            # cycle trước đã chết) nhưng export token cycle login-OK gần nhất.
            if cycle == 1:
                return UpiQrResult(
                    ok=False, email=masked_email,
                    error=_sanitize_proxy(last.login_error or "login fail: unknown"),
                    elapsed_seconds=monotonic() - started,
                    cycle_count=cycle, proxy_used=current_login_proxy,
                )
            break
        if last.early_error:
            break  # terminal non-retryable (no free offer)
        if last.final_approved or fatal_approve_error:
            break
        if not _should_retry_cycle(approve_attempts, cycle):
            break  # không phải toàn IP/edge-reject → không retry (Phase 1 helper)
        # else: toàn blocked/403/429 → vòng kế (nếu còn cycle + budget).

    elapsed = monotonic() - started
    # last luôn != None (cycle 1 luôn chạy); guard defensive.
    if last is None:  # pragma: no cover — bất khả
        return UpiQrResult(
            ok=False, email=masked_email, error="no cycle executed",
            elapsed_seconds=elapsed, cycle_count=cycle_used,
            proxy_used=current_login_proxy,
        )

    # Determine success (dùng cycle cuối CHẠY XONG). Ưu tiên error:
    # login fail (cycle>1) > early (no-free-offer) > fatal > confirm > approve > qr.
    if not last.login_ok:
        # Chỉ tới đây ở cycle>1 login fail (cycle 1 login fail đã early-return).
        error_msg = last.login_error or "login fail: unknown"
    elif last.early_error:
        error_msg = last.early_error
    elif fatal_approve_error:
        error_msg = fatal_approve_error
    elif not last.final_confirmed:
        error_msg = "confirm thất bại với mọi variant"
    elif not last.final_approved:
        error_msg = (
            f"approve không thành công sau {len(approve_attempts)} attempts "
            f"(retries={approve_retries}"
            + (f", cycles={cycle_used}" if cycle_used > 1 else "") + ")"
        )
    elif not last.qr_path:
        error_msg = last.qr_reason or "no QR generated"
    else:
        error_msg = None

    ok = error_msg is None
    _safe_log(_fmt_step(
        "upi", "done", "ok" if ok else "fail",
        (f"qr={'yes' if last.qr_path else 'no'}  approved={'yes' if last.final_approved else 'no'}  "
         f"cycles={cycle_used}  total={elapsed:.1f}s")
        + (f"  error={error_msg}" if error_msg else ""),
    ))

    return UpiQrResult(
        ok=ok,
        email=masked_email,
        amount=last.amount,
        return_url=last.return_url,
        checkout_session=str(last.session_id)[:18] + "..." if last.session_id else "",
        qr_path=last.qr_path,
        qr_source=last.qr_source,
        qr_source_url=last.qr_image_url,
        qr_reason=last.qr_reason,
        qr_expires_at=last.qr_expires_at,
        has_upi_uri=bool(last.upi_uri),
        has_qr_image_url=bool(last.qr_image_url),
        confirm_attempts=_summarize_confirm(confirm_attempts),
        approve_attempts=_summarize_approve(approve_attempts),
        page_refresh_attempts=_summarize_refresh(page_refresh_attempts),
        backend_exception_count=backend_exception_count,
        error=_sanitize_proxy(error_msg) if error_msg else None,  # RT C2 backstop
        elapsed_seconds=elapsed,
        cycle_count=cycle_used,
        # Auth artifacts của cycle login-OK gần nhất (= cycle cuối khi success;
        # = cycle trước khi cycle cuối login fail). Token độc lập cs_live nên vẫn
        # export được; proxy đi kèm = đúng IP minted token (RT C3).
        access_token=last_good_token,
        session_cookies=(
            last_good_session.get("__cookies")
            if isinstance(last_good_session, dict)
            else None
        ),
        proxy_used=last_good_proxy,
    )


__all__ = [
    "PROMO", "PROXY_FROM_STEP", "DO_CONFIRM", "DO_APPROVE",
    "APPROVE_DELAY", "APPROVE_PROXY_BATCH",
    "APPROVE_BACKEND_EXCEPTION_CONSECUTIVE", "CONFIRM_VARIANTS",
    "UpiQrResult", "UpiQrError", "run_upi_qr_probe",
]
