"""Telegram account lookup via Telethon user session (optional feature).

Important rules:
- Bot API alone cannot look up users by phone; this module uses a user session.
- Never prompts interactively here (`login.py` does that).  This module only uses
  `connect()` + `is_user_authorized()` and fails closed with clear status codes.
- Imported contacts are removed in `finally` with `DeleteContactsRequest`.
- No message is ever sent to a target user; returning a contact card to the
  requester is done by the bot itself (`answer_contact`).
"""

from __future__ import annotations

import asyncio
import logging
import secrets
from pathlib import Path
from typing import Any, Callable

from telethon import utils
from telethon.errors import (
    FloodWaitError,
    PhoneNumberInvalidError,
    RPCError,
)
from telethon.tl.functions.contacts import DeleteContactsRequest, ImportContactsRequest
from telethon.tl.types import InputPhoneContact, InputUser

import config
from phoneinfo import normalize_phone, to_english_digits

logger = logging.getLogger(__name__)

# Status codes returned by find():
#   found, not_found, disabled, no_session, session_unauthorized, invalid_number,
#   flood_wait, unavailable, error


def _status_payload(status: str, **extra: Any) -> dict[str, Any]:
    found = extra.pop("found", None)
    available = extra.pop("available", status in {"found", "not_found"})
    base = {
        "status": status,
        "available": available,
        "found": found,
        "user_id": None,
        "username": "",
        "first_name": "",
        "last_name": "",
        "phone": "",
        "phone_display": "",
        "count": 0,
        "wait_seconds": 0,
        "error": "",
        "note": "",
    }
    base.update(extra)
    return base


class TelegramLookup:
    """Lazy, serialized Telethon lookup service with injectable client factory."""

    def __init__(
        self,
        *,
        client: Any | None = None,
        client_factory: Callable[[], Any] | None = None,
        session_file_path: str | Path | None = None,
        check_credentials: bool | None = None,
    ) -> None:
        self._client = client
        self._client_factory = client_factory
        # When a ready client instance is injected we trust the caller; otherwise
        # (real runtime or client_factory) credentials and .session file are checked.
        self._check_credentials = (
            client is None if check_credentials is None else bool(check_credentials)
        )
        self._session_override = (
            Path(session_file_path) if session_file_path is not None else None
        )
        self._connected = False
        self._lock: asyncio.Lock | None = None
        self._lock_loop: asyncio.AbstractEventLoop | None = None

    def _session_path(self) -> Path:
        return self._session_override or config.get_config().session_file()

    def _get_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._lock is None or self._lock_loop is not loop:
            self._lock = asyncio.Lock()
            self._lock_loop = loop
        return self._lock

    def _build_client(self) -> Any:
        if self._client_factory is not None:
            return self._client_factory()
        from telethon import TelegramClient

        cfg = config.get_config()
        session_base = cfg.session_base()
        session_base.parent.mkdir(parents=True, exist_ok=True)
        return TelegramClient(
            str(session_base),
            int(cfg.api_id),
            cfg.api_hash,
            receive_updates=False,
            connection_retries=2,
            retry_delay=1,
            timeout=15,
        )

    async def _disconnect_client(self) -> None:
        client = self._client
        self._connected = False
        if client is None:
            return
        try:
            if client.is_connected():
                await client.disconnect()
        except Exception:
            try:
                await client.disconnect()
            except Exception:
                pass

    async def _ensure_connected(self) -> tuple[bool, str]:
        """Ensure non-interactive connection and user authorization."""
        if self._client is None:
            try:
                self._client = self._build_client()
            except Exception as exc:
                logger.warning("Failed to build Telethon client: %s", type(exc).__name__)
                return False, "unavailable"

        client = self._client
        try:
            connected = bool(client.is_connected())
        except Exception:
            connected = False

        if not connected:
            try:
                await client.connect()
            except Exception as exc:
                logger.warning("Could not connect to Telegram: %s", type(exc).__name__)
                await self._disconnect_client()
                return False, "unavailable"
        self._connected = True

        try:
            authorized = bool(await client.is_user_authorized())
        except Exception as exc:
            logger.warning("Could not check session authorization: %s", type(exc).__name__)
            return False, "unavailable"
        if not authorized:
            logger.warning("Telegram session exists but is not authorized; run python login.py.")
            await self._disconnect_client()
            return False, "session_unauthorized"
        return True, "ok"

    def _precheck(self) -> dict[str, Any] | None:
        cfg = config.get_config()
        if self._check_credentials:
            if not cfg.api_id or not cfg.api_hash:
                return _status_payload(
                    "disabled",
                    note="API_ID و API_HASH در فایل .env تنظیم نشده‌اند.",
                )
            if not self._session_path().exists():
                return _status_payload(
                    "no_session",
                    note="فایل session وجود ندارد؛ ابتدا python login.py را اجرا کنید.",
                )
        return None

    async def warmup(self) -> dict[str, Any]:
        """Optional non-fatal check at startup."""
        pre = self._precheck()
        if pre is not None:
            st_code = str(pre.get("status") or "disabled")
            reason_en = {
                "disabled": "API_ID/API_HASH not set in .env",
                "no_session": "session file missing (run python login.py first)",
            }.get(st_code, st_code)
            logger.info("Telegram lookup is disabled (%s); bot continues without it.", reason_en)
            return pre
        async with self._get_lock():
            ok, status_code = await self._ensure_connected()
            if ok:
                logger.info("Telegram lookup is active.")
                return _status_payload("ready", available=True)
            return _status_payload(status_code, available=False)

    @staticmethod
    def _input_user(u: Any) -> InputUser | None:
        if u is None or getattr(u, "is_self", False):
            return None
        try:
            return utils.get_input_user(u)
        except Exception:
            uid = getattr(u, "id", None)
            if uid is None:
                return None
            try:
                ah = int(getattr(u, "access_hash", 0) or 0)
                return InputUser(user_id=int(uid), access_hash=ah)
            except Exception:
                return None

    async def _cleanup_contacts(self, client: Any, users: list[Any]) -> bool:
        ids = []
        for u in users:
            iu = self._input_user(u)
            if iu is not None and iu not in ids:
                ids.append(iu)
        if not ids:
            return True
        try:
            await client(DeleteContactsRequest(id=ids))
            return True
        except Exception as exc:
            logger.warning("Failed to clean up temporary contact: %s", type(exc).__name__)
            return False

    async def find(self, phone: object) -> dict[str, Any]:
        pre = self._precheck()
        if pre is not None:
            return pre

        canon = normalize_phone(phone)
        if not canon:
            digits = "".join(ch for ch in to_english_digits(phone) if ch.isdigit())
            canon = digits if 10 <= len(digits) <= 15 else ""
        if not canon:
            return _status_payload("invalid_number", found=None, available=False, note="شماره معتبر نیست.")

        e164 = "+" + canon
        client = None
        async with self._get_lock():
            ok, status_code = await self._ensure_connected()
            if not ok:
                return _status_payload(status_code, found=None, available=False)
            client = self._client

            users: list[Any] = []
            imported = None
            max_attempts = max(1, int(config.get_config().lookup_retries) + 1)
            max_wait = int(config.get_config().lookup_max_flood_wait)

            for attempt in range(max_attempts):
                contact = InputPhoneContact(
                    client_id=secrets.randbelow(2**62 - 1) + 1,
                    phone=canon,
                    first_name="Check",
                    last_name="",
                )
                try:
                    imported = await client(ImportContactsRequest(contacts=[contact]))
                    break
                except FloodWaitError as exc:
                    seconds = int(getattr(exc, "seconds", 0) or 0)
                    if attempt + 1 < max_attempts and 0 <= seconds <= max_wait:
                        await asyncio.sleep(seconds + 1)
                        continue
                    return _status_payload(
                        "flood_wait",
                        found=None,
                        available=True,
                        wait_seconds=seconds,
                        note="تلگرام درخواست‌ها را موقتاً محدود کرده است.",
                    )
                except PhoneNumberInvalidError:
                    return _status_payload("invalid_number", found=False, available=True)
                except RPCError as exc:
                    logger.warning("Telegram RPC error during lookup: %s", type(exc).__name__)
                    return _status_payload("error", found=None, available=True, error=type(exc).__name__)
                except Exception as exc:
                    logger.warning("Unexpected Telegram lookup error: %s", type(exc).__name__)
                    return _status_payload("error", found=None, available=True, error=type(exc).__name__)

            if imported is None:
                return _status_payload("error", found=None, available=True)

            users = list(getattr(imported, "users", None) or [])
            try:
                if not users:
                    return _status_payload(
                        "not_found",
                        found=False,
                        available=True,
                        phone=canon,
                        phone_display=e164,
                        note="ممکن است کاربر وجود داشته باشد ولی به دلیل تنظیمات حریم خصوصی قابل مشاهده نباشد.",
                    )

                u = users[0]
                first_name = str(getattr(u, "first_name", "") or "")
                last_name = str(getattr(u, "last_name", "") or "")
                username = str(getattr(u, "username", "") or "")
                uid = getattr(u, "id", None)
                return _status_payload(
                    "found",
                    found=True,
                    available=True,
                    user_id=uid,
                    username=username,
                    first_name=first_name,
                    last_name=last_name,
                    phone=canon,
                    phone_display=e164,
                    count=len(users),
                    note="بر اساس نتیجهٔ ImportContacts یافت شد.",
                )
            except Exception as exc:
                logger.warning("Failed to process Telegram user result: %s", type(exc).__name__)
                return _status_payload("error", found=None, available=True, error=type(exc).__name__)
            finally:
                await self._cleanup_contacts(client, users)

    async def close(self) -> None:
        async with self._get_lock():
            await self._disconnect_client()
            self._client = None
            self._connected = False


lookup_service = TelegramLookup()
service = lookup_service


async def find(phone: object) -> dict[str, Any]:
    return await lookup_service.find(phone)


async def warmup() -> dict[str, Any]:
    return await lookup_service.warmup()


async def close() -> None:
    await lookup_service.close()


def mask_phone(phone: object) -> str:
    digits = normalize_phone(phone) or "".join(
        c for c in to_english_digits(phone) if c.isdigit()
    )
    if len(digits) < 6:
        return "****"
    return f"{digits[:4]}****{digits[-3:]}"
