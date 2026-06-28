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
        # Danh sách worker group (multi-group). Phần tử [0] đóng vai trò chat_id
        # legacy cho code đọc đơn (send_test, debug endpoint, resend).
        self._worker_chat_ids: list[str] = []
        self._admin_chat_id: str | None = None

    @staticmethod
    def _clean_worker_ids(ids: Any) -> list[str]:
        """Clean list chat id: strip, drop empty/non-str."""
        if not isinstance(ids, (list, tuple)):
            return []
        out: list[str] = []
        for x in ids:
            cleaned = _clean_config_value(x)
            if cleaned:
                out.append(cleaned)
        return out

    # ── Config ──────────────────────────────────────────────────────────
    def apply_settings(self, settings: dict[str, Any]) -> None:
        """Hydrate từ settings dict lúc startup. Chỉ set khi key có mặt.

        Resolve-priority worker groups: ``telegram.worker_chat_ids`` (list mới)
        thắng; nếu absent/empty → fallback ``telegram.chat_id`` legacy.
        """
        if "upi.notify_enabled" in settings:
            self._enabled = bool(settings["upi.notify_enabled"])
        if "telegram.bot_token" in settings:
            self._bot_token = _clean_config_value(settings["telegram.bot_token"])
        worker_present = "telegram.worker_chat_ids" in settings
        chat_present = "telegram.chat_id" in settings
        if worker_present or chat_present:
            ids = self._clean_worker_ids(settings.get("telegram.worker_chat_ids"))
            if not ids:
                legacy = _clean_config_value(settings.get("telegram.chat_id"))
                if legacy:
                    ids = [legacy]
            if ids or worker_present:
                self._worker_chat_ids = ids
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
        worker_chat_ids: Any = None,
        admin_chat_id: object = _UNSET,
        *,
        chat_id: object = _UNSET,
    ) -> None:
        """Set credentials live (không cần restart).

        ``worker_chat_ids`` ưu tiên: list → multi-group; str → single legacy;
        None → fallback ``chat_id`` kwarg (legacy caller) hoặc clear.
        """
        self._bot_token = _clean_config_value(bot_token)
        if worker_chat_ids is None:
            if chat_id is not _UNSET:
                raw = [chat_id] if chat_id is not None else []
            else:
                raw = []
        elif isinstance(worker_chat_ids, str):
            raw = [worker_chat_ids]
        else:
            raw = list(worker_chat_ids)
        self._worker_chat_ids = self._clean_worker_ids(raw)
        if admin_chat_id is not _UNSET:
            self._admin_chat_id = _clean_config_value(admin_chat_id)
        self._ensure_distinct_chats()

    def _ensure_distinct_chats(self) -> None:
        """Fail-safe: never route admin combo to any worker group."""
        if self._admin_chat_id and self._admin_chat_id in self._worker_chat_ids:
            self._admin_chat_id = None

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def configured(self) -> bool:
        return bool(self._bot_token and self._worker_chat_ids)

    @property
    def bot_token(self) -> str | None:
        return self._bot_token

    @property
    def chat_id(self) -> str | None:
        """Worker group đầu tiên (backward-compat cho caller đọc đơn)."""
        return self._worker_chat_ids[0] if self._worker_chat_ids else None

    @property
    def worker_chat_ids(self) -> list[str]:
        return list(self._worker_chat_ids)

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
        """Gửi 1 tin test vào MỌI worker group để verify token + từng chat_id."""
        if not self.configured:
            raise TelegramNotifyError("bot_token/chat_id chưa cấu hình")

        targets = self._worker_chat_ids
        ts = datetime.now(_TZ_VN).strftime(_TIME_FMT)
        total = len(targets)
        results: list[dict[str, Any]] = []
        errors: list[str] = []
        for idx, chat_id in enumerate(targets, start=1):
            text = (
                "✅ <b>gpt_signup_hybrid</b> — Telegram đã kết nối.\n"
                f"Worker group {idx}/{total} (<code>{chat_id}</code>)\n"
                f"<i>{ts} (VN)</i>"
            )
            try:
                payload = await self._send_message({
                    "chat_id": chat_id,
                    "text": text,
                    "parse_mode": "HTML",
                })
            except TelegramNotifyError as exc:
                errors.append(f"group {idx} ({chat_id}): {exc}")
                if log:
                    log(_tg_line("test", "✗", f"group {idx}/{total} {chat_id}: {exc}"))
                continue
            results.append(payload)
            if log:
                log(_tg_line("test", "✓", f"group {idx}/{total} {chat_id} OK"))

        if errors and not results:
            raise TelegramNotifyError("; ".join(errors))
        return {"sent": len(results), "total": total, "errors": errors}

    async def notify_upi_qr(
        self,
        *,
        email: str,
        qr_path: str | None,
        qr_expires_at: int | None,
        chat_id: str | None = None,
        log: LogFn | None = None,
    ) -> int | None:
        """Gửi QR + caption vào worker group được chỉ định, trả message_id.

        ``chat_id`` None → gửi vào worker group đầu tiên (legacy/resend path).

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
        target = chat_id or self.chat_id
        if not target:
            _log(_tg_line("skip", "—", "không có worker group"))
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
        mp.addpart(name="chat_id", data=str(target).encode("utf-8"))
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
        chat_id: str | None = None,
        log: LogFn | None = None,
    ) -> bool:
        """Reply trạng thái Plus-check vào đúng QR message của worker group.

        ``chat_id`` None → fallback worker group đầu tiên.
        """
        target = chat_id or self.chat_id
        if not self.configured or message_id is None or not target:
            if log:
                log(_tg_line("tag skip", "—", "worker chưa cấu hình/message_id trống"))
            return False
        if outcome not in _WORKER_OUTCOME_TEXT:
            raise ValueError(f"outcome không hợp lệ: {outcome}")

        await self._send_message({
            "chat_id": target,
            "text": _WORKER_OUTCOME_TEXT[outcome],
            "reply_to_message_id": message_id,
        })
        if log:
            log(_tg_line("tag worker", "✓", outcome))
        return True

    async def update_group_tally(
        self,
        chat_id: str,
        stats: dict[str, int],
        *,
        message_id: int | None = None,
        log: LogFn | None = None,
    ) -> int | None:
        """Gửi (message_id=None) hoặc edit tally batch của 1 worker group.

        Trả message_id hiện hành (None nếu fail). ``_call`` RAISES
        ``TelegramNotifyError`` khi edit fail (message bị xóa tay / không sửa
        được) → bắt try/except, gửi message mới thay thế.
        """
        from curl_cffi.requests import AsyncSession

        text = (
            f"📊 Batch: ✅ {stats.get('plus', 0)}  "
            f"⌛ {stats.get('expired', 0)}  ❌ {stats.get('error', 0)}"
        )
        async with AsyncSession() as sess:
            if message_id is None:
                resp = await self._call(
                    sess, "sendMessage", data={"chat_id": chat_id, "text": text}
                )
                return (resp.get("result") or {}).get("message_id")
            try:
                await self._call(
                    sess,
                    "editMessageText",
                    data={"chat_id": chat_id, "message_id": message_id, "text": text},
                )
                return message_id
            except TelegramNotifyError:
                resp = await self._call(
                    sess, "sendMessage", data={"chat_id": chat_id, "text": text}
                )
                return (resp.get("result") or {}).get("message_id")

    async def discover_chats(self, *, log: LogFn | None = None) -> dict[str, Any]:
        """One-shot quét nhóm bot thấy được qua getUpdates (best-effort).

        Trả ``{chats: [{id, title, type}]}`` hoặc ``{chats: [], warning: code}``.
        KHÔNG xác nhận offset (giữ updates cho consumer khác). webhook active →
        warning (getUpdates xung đột webhook). ``_call`` raise → warning code cố
        định (KHÔNG nội suy exc — chứa raw upstream payload có thể rò ra UI).
        """
        if not self._bot_token:
            return {"chats": [], "warning": "no_token"}
        from curl_cffi.requests import AsyncSession

        try:
            async with AsyncSession() as sess:
                wh = await self._call(sess, "getWebhookInfo", data={})
                if (wh.get("result") or {}).get("url"):
                    return {"chats": [], "warning": "webhook_active"}
                upd = await self._call(
                    sess,
                    "getUpdates",
                    data={
                        "allowed_updates": '["message","my_chat_member"]',
                        "timeout": 0,
                        "limit": 100,
                    },
                )
        except TelegramNotifyError:
            return {"chats": [], "warning": "api_error"}

        seen: dict[str, dict[str, str]] = {}
        for u in upd.get("result", []):
            if not isinstance(u, dict):
                continue
            chat = None
            for v in u.values():
                if isinstance(v, dict) and isinstance(v.get("chat"), dict):
                    chat = v["chat"]
                    break
            if not chat or chat.get("type") not in ("group", "supergroup", "channel"):
                continue
            cid = str(chat["id"])
            # Defense-in-depth: strip control chars + clamp len. Escape thật ở UI
            # bằng textContent (title do người tạo group đặt — attacker-controlled).
            raw_title = chat.get("title") or cid
            title = str(raw_title).replace("\n", " ").replace("\r", " ")[:128]
            seen[cid] = {"id": cid, "title": title, "type": chat["type"]}
        return {"chats": list(seen.values())}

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
