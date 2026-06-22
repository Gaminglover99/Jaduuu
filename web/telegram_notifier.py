"""Telegram notifier — route QR UPI và combo account vào hai group Telegram.

Single source of truth cho config là Settings Store (`telegram.bot_token`,
`telegram.chat_id`, `telegram.admin_chat_id`, `upi.notify_enabled`). Notifier
hydrate qua `apply_settings` lúc startup và cập nhật live qua setters.

Worker group nhận QR + caption và reply kết quả Plus-check. Admin group chỉ
nhận combo sau khi account được xác nhận lên Plus.

Dùng curl_cffi.AsyncSession (đồng nhất với phần còn lại của repo). Fail-fast,
không nuốt lỗi: trả dict kết quả + raise TelegramNotifyError khi gửi fail để
caller (UpiJobManager) log vào job.
"""
from __future__ import annotations

import html
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Literal
from zoneinfo import ZoneInfo

LogFn = Callable[[str], None]
WorkerOutcome = Literal["plus", "expired", "error"]

_API_BASE = "https://api.telegram.org/bot{token}/{method}"
_TZ_VN = ZoneInfo("Asia/Ho_Chi_Minh")
_TZ_IN = ZoneInfo("Asia/Kolkata")
_TIME_FMT = "%H:%M:%S %d/%m/%Y"
# Reply trạng thái Plus-check — song ngữ EN / VI (dòng 1 English, dòng 2 tiếng Việt).
_WORKER_OUTCOME_TEXT: dict[WorkerOutcome, str] = {
    "plus": "✅ Plus active\n✅ Đã lên Plus",
    "expired": "⌛ Expired / not on Plus\n⌛ Hết hạn / chưa lên Plus",
    "error": "⚠️ Check failed (token/proxy/network)\n⚠️ Không kiểm tra được (token/proxy/mạng)",
}
_UNSET = object()

# Format đồng nhất với upi_runner: "[tg]   label[16ch] icon  detail"
_TG_LABEL_WIDTH = 16


def _tg_line(label: str, icon: str, detail: str = "") -> str:
    line = f"[tg]   {label.ljust(_TG_LABEL_WIDTH)}{icon}"
    if detail:
        line += f"  {detail}"
    return line


def _clean_config_value(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    value = value.strip()
    return value or None


class TelegramNotifyError(Exception):
    """Gửi Telegram thất bại (HTTP non-200 hoặc API ok=false)."""


def _fmt_amount(amount: int) -> str:
    if not amount:
        return "-"
    return f"₹{amount / 100:.2f}"


def _fmt_expiry(expires_at: int | None) -> str:
    """Format hết hạn theo giờ VN + IN, mỗi múi 1 dòng. None → 'không xác định'."""
    if not expires_at:
        return "Hết hạn: không xác định"
    vn = datetime.fromtimestamp(expires_at, _TZ_VN).strftime(_TIME_FMT)
    inn = datetime.fromtimestamp(expires_at, _TZ_IN).strftime(_TIME_FMT)
    return f"Hết hạn: {vn} VN\nExpired: {inn} IN"


def _mask_email(email: str | None) -> str:
    """Ẩn email cho hiển thị Telegram: giữ alias trừ 3 ký tự cuối + ẩn domain trừ TLD.

    Ví dụ: ``lantrinh1xyz@hotmail.com`` → ``lantrinh1***@****.com``.
    Alias có ≤ 3 ký tự → toàn bộ thay bằng ``***``.
    Domain không có dot/TLD → thay bằng ``****``.
    Email rỗng / không hợp lệ → ``***@****``.
    """
    if not email or "@" not in email:
        return "***@****"
    local, _, domain = email.partition("@")
    if not local:
        masked_local = "***"
    elif len(local) <= 3:
        masked_local = "***"
    else:
        masked_local = local[:-3] + "***"

    dot = domain.rfind(".")
    if dot <= 0 or dot == len(domain) - 1:
        masked_domain = "****"
    else:
        masked_domain = "****" + domain[dot:]

    return f"{masked_local}@{masked_domain}"


class TelegramNotifier:
    """Quản lý config + gửi thông báo Telegram. Singleton qua get_telegram_notifier()."""

    def __init__(self) -> None:
        self._enabled: bool = False
        self._bot_token: str | None = None
        self._chat_id: str | None = None
        self._admin_chat_id: str | None = None

    # ── Config ──────────────────────────────────────────────────────────
    def apply_settings(self, settings: dict[str, Any]) -> None:
        """Hydrate từ settings dict lúc startup. Chỉ set khi key có mặt."""
        if "upi.notify_enabled" in settings:
            self._enabled = bool(settings["upi.notify_enabled"])
        if "telegram.bot_token" in settings:
            self._bot_token = _clean_config_value(settings["telegram.bot_token"])
        if "telegram.chat_id" in settings:
            self._chat_id = _clean_config_value(settings["telegram.chat_id"])
        if "telegram.admin_chat_id" in settings:
            self._admin_chat_id = _clean_config_value(
                settings["telegram.admin_chat_id"]
            )
        self._ensure_distinct_chats()

    def set_enabled(self, enabled: bool) -> None:
        self._enabled = bool(enabled)

    def set_credentials(
        self,
        bot_token: str | None,
        chat_id: str | None,
        admin_chat_id: object = _UNSET,
    ) -> None:
        self._bot_token = _clean_config_value(bot_token)
        self._chat_id = _clean_config_value(chat_id)
        if admin_chat_id is not _UNSET:
            self._admin_chat_id = _clean_config_value(admin_chat_id)
        self._ensure_distinct_chats()

    def _ensure_distinct_chats(self) -> None:
        """Fail-safe: never route admin combo to the worker group."""
        if self._chat_id and self._admin_chat_id and self._chat_id == self._admin_chat_id:
            self._admin_chat_id = None

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def configured(self) -> bool:
        return bool(self._bot_token and self._chat_id)

    @property
    def bot_token(self) -> str | None:
        return self._bot_token

    @property
    def chat_id(self) -> str | None:
        return self._chat_id

    @property
    def admin_chat_id(self) -> str | None:
        return self._admin_chat_id

    # ── Telegram API ────────────────────────────────────────────────────
    async def _call(self, sess: Any, method: str, *, data: dict[str, Any],
                    multipart: Any | None = None) -> dict[str, Any]:
        """Gọi 1 method Telegram Bot API.

        ``data``: dict text fields (chat_id, caption, parse_mode, text, ...).
        ``multipart``: ``curl_cffi.CurlMime`` instance khi gửi kèm file
            (sendPhoto/sendDocument). Khi multipart != None, phải gắn cả text
            fields vào multipart luôn — curl_cffi không cho dùng đồng thời
            ``data`` + ``multipart``. Caller phụ trách chuyện này; method này
            chỉ nhận MỘT trong hai.
        """
        url = _API_BASE.format(token=self._bot_token, method=method)
        if multipart is not None:
            resp = await sess.post(url, multipart=multipart, timeout=30)
        else:
            resp = await sess.post(url, data=data, timeout=30)
        try:
            payload = resp.json()
        except Exception as exc:  # noqa: BLE001
            raise TelegramNotifyError(
                f"{method} HTTP {resp.status_code}: non-JSON response"
            ) from exc
        if resp.status_code != 200 or not payload.get("ok"):
            desc = payload.get("description") if isinstance(payload, dict) else None
            raise TelegramNotifyError(
                f"{method} failed: HTTP {resp.status_code} {desc or payload}"
            )
        return payload

    async def _send_message(self, data: dict[str, Any]) -> dict[str, Any]:
        from curl_cffi.requests import AsyncSession

        async with AsyncSession() as sess:
            return await self._call(sess, "sendMessage", data=data)

    async def send_test(self, *, log: LogFn | None = None) -> dict[str, Any]:
        """Gửi 1 tin test để verify token + chat_id."""
        if not self.configured:
            raise TelegramNotifyError("bot_token/chat_id chưa cấu hình")

        text = (
            "✅ <b>gpt_signup_hybrid</b> — Telegram đã kết nối.\n"
            f"<i>{datetime.now(_TZ_VN).strftime(_TIME_FMT)} (VN)</i>"
        )
        payload = await self._send_message({
            "chat_id": self._chat_id,
            "text": text,
            "parse_mode": "HTML",
        })
        if log:
            log(_tg_line("test", "✓", "sendMessage OK"))
        return payload

    async def notify_upi_qr(
        self,
        *,
        email: str,
        qr_path: str | None,
        qr_expires_at: int | None,
        log: LogFn | None = None,
    ) -> int | None:
        """Gửi QR + caption vào worker group và trả Telegram message_id.

        Returns:
            message_id nếu đã gửi; None nếu skip.
        Raises:
            TelegramNotifyError nếu gửi thất bại.
        """
        def _log(msg: str) -> None:
            if log:
                log(msg)

        if not self._enabled:
            return None
        if not self.configured:
            _log(_tg_line("skip", "—", "chưa cấu hình bot_token/chat_id"))
            return None
        if not qr_path:
            _log(_tg_line("skip", "—", "job không có QR file"))
            return None
        path = Path(qr_path)
        if not path.exists():
            _log(_tg_line("skip", "—", f"QR file không tồn tại: {path.name}"))
            return None

        is_svg = path.suffix.lower() == ".svg"
        # Worker chỉ cần email masked và thời gian hết hạn; không gửi combo.
        caption = "\n".join([
            "🟢 <b>UPI QR — ChatGPT Plus (IN)</b>",
            f"Email: {html.escape(_mask_email(email))}",
            _fmt_expiry(qr_expires_at),
        ])

        from curl_cffi import CurlMime
        from curl_cffi.requests import AsyncSession

        content = path.read_bytes()
        media_field = "document" if is_svg else "photo"
        method = "sendDocument" if is_svg else "sendPhoto"
        mime_type = "image/svg+xml" if is_svg else "image/png"

        # Build multipart: tất cả text fields PHẢI gắn vào CurlMime cùng file
        # vì curl_cffi không cho dùng đồng thời data= + multipart=.
        mp = CurlMime()
        mp.addpart(name="chat_id", data=str(self._chat_id).encode("utf-8"))
        mp.addpart(name="caption", data=caption.encode("utf-8"))
        mp.addpart(name="parse_mode", data=b"HTML")
        mp.addpart(
            name=media_field,
            content_type=mime_type,
            filename=path.name,
            data=content,
        )

        async with AsyncSession() as sess:
            try:
                media_payload = await self._call(sess, method, data={}, multipart=mp)
            finally:
                mp.close()
            result = media_payload.get("result")
            message_id = result.get("message_id") if isinstance(result, dict) else None

        _log(_tg_line("sent", "✓", f"QR worker message_id={message_id}"))
        return message_id if isinstance(message_id, int) else None

    async def tag_worker_qr(
        self,
        message_id: int | None,
        outcome: WorkerOutcome,
        *,
        log: LogFn | None = None,
    ) -> bool:
        """Reply trạng thái Plus-check vào đúng QR message của worker."""
        if not self.configured or message_id is None:
            if log:
                log(_tg_line("tag skip", "—", "worker chưa cấu hình/message_id trống"))
            return False
        if outcome not in _WORKER_OUTCOME_TEXT:
            raise ValueError(f"outcome không hợp lệ: {outcome}")

        await self._send_message({
            "chat_id": self._chat_id,
            "text": _WORKER_OUTCOME_TEXT[outcome],
            "reply_to_message_id": message_id,
        })
        if log:
            log(_tg_line("tag worker", "✓", outcome))
        return True

    async def notify_admin_combo(
        self,
        email: str,
        password: str,
        secret: str | None,
        *,
        log: LogFn | None = None,
    ) -> bool:
        """Gửi combo plain preformatted vào admin group sau khi xác nhận Plus."""
        if not self._bot_token or not self._admin_chat_id:
            if log:
                log(_tg_line("admin skip", "—", "admin_chat_id chưa cấu hình"))
            return False
        combo = html.escape(f"{email}|{password}|{secret or ''}")

        await self._send_message({
            "chat_id": self._admin_chat_id,
            "text": f"<pre>{combo}</pre>",
            "parse_mode": "HTML",
        })
        if log:
            log(_tg_line("admin combo", "✓", "sendMessage OK"))
        return True


# ── Singleton ───────────────────────────────────────────────────────────
_notifier: TelegramNotifier | None = None


def get_telegram_notifier() -> TelegramNotifier:
    global _notifier  # noqa: PLW0603
    if _notifier is None:
        _notifier = TelegramNotifier()
    return _notifier
