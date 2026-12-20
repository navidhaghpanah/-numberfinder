"""One-time interactive Telethon login to create ``SESSION_NAME.session``.

Run this locally or on the VPS terminal (never inside a non-interactive bot loop):
    python login.py

Use a secondary Telegram account.  The resulting .session file is equivalent to a
login credential and is ignored by git.
"""

from __future__ import annotations

import asyncio
import getpass
import sys
from pathlib import Path

from telethon import TelegramClient
from telethon.errors import (
    FloodWaitError,
    PhoneCodeExpiredError,
    PhoneCodeInvalidError,
    PhoneNumberBannedError,
    PhoneNumberInvalidError,
    SessionPasswordNeededError,
)

import config


async def _login(session_base: Path | None = None) -> int:
    cfg = config.get_config()
    if not cfg.api_id or not cfg.api_hash:
        print(
            "خطا: API_ID و API_HASH در .env تنظیم نشده‌اند.\n"
            "ابتدا از https://my.telegram.org بگیرید و در .env بگذارید:\n"
            "  cp .env.example .env\n"
            "سپس API_ID و API_HASH را وارد کنید.",
            file=sys.stderr,
        )
        return 2

    sb = session_base or cfg.session_base()
    sb.parent.mkdir(parents=True, exist_ok=True)
    client = TelegramClient(str(sb), int(cfg.api_id), cfg.api_hash)

    print("=" * 62)
    print("ساخت session کاربری برای قابلیت «چک تلگرام»")
    print("توصیهٔ جدی: فقط از حساب فرعی استفاده کنید.")
    print("فایل .session مثل رمز عبور است؛ آن را هیچ‌وقت آپلود یا اشتراک نکنید.")
    print("=" * 62)

    await client.connect()
    try:
        if await client.is_user_authorized():
            me = await client.get_me()
            name = " ".join(x for x in [getattr(me, "first_name", ""), getattr(me, "last_name", "")] if x)
            print(f"این session از قبل فعال است: {name} (id={getattr(me, 'id', '?')})")
            print(f"فایل آماده است: {cfg.session_file().name}")
            return 0

        phone = input("شمارهٔ حساب فرعی با کد کشور (مثلاً +98912xxxxxxx): ").strip()
        phone = phone.replace(" ", "")
        if not phone.startswith("+"):
            print("لطفاً شماره را با + و کد کشور وارد کنید (مثلاً +98912...).", file=sys.stderr)
            return 1

        try:
            sent = await client.send_code_request(phone)
        except PhoneNumberInvalidError:
            print("شمارهٔ واردشده در تلگرام معتبر نیست.", file=sys.stderr)
            return 1
        except PhoneNumberBannedError:
            print("این شماره در تلگرام بن شده است.", file=sys.stderr)
            return 1
        except FloodWaitError as exc:
            print(f"به دلیل محدودیت تلگرام، {exc.seconds} ثانیه دیگر تلاش کنید.", file=sys.stderr)
            return 1

        print("کد ورود به حساب تلگرام شما ارسال شد.")
        for _ in range(3):
            code = input("کد ورود (بدون فاصله): ").strip().replace(" ", "").replace("-", "")
            try:
                await client.sign_in(phone=phone, code=code, phone_code_hash=sent.phone_code_hash)
                break
            except PhoneCodeExpiredError:
                print("کد منقضی شده است؛ اسکریپت را دوباره اجرا کنید.", file=sys.stderr)
                return 1
            except PhoneCodeInvalidError:
                print("کد اشتباه است؛ دوباره تلاش کنید.")
            except SessionPasswordNeededError:
                break
        else:
            print("تعداد تلاش‌ها تمام شد.", file=sys.stderr)
            return 1

        if not await client.is_user_authorized():
            for _ in range(3):
                password = getpass.getpass("رمز ورود دو مرحله‌ای (۲FA) را مخفی وارد کنید: ")
                try:
                    await client.sign_in(password=password)
                    break
                except Exception as exc:  # PasswordHashInvalidError etc.
                    if type(exc).__name__ == "PasswordHashInvalidError":
                        print("رمز دومرحله‌ای اشتباه است؛ دوباره تلاش کنید.")
                        continue
                    raise
            else:
                print("رمز دومرحله‌ای پذیرفته نشد.", file=sys.stderr)
                return 1

        if not await client.is_user_authorized():
            print("ورود کامل نشد.", file=sys.stderr)
            return 1

        me = await client.get_me()
        name = " ".join(x for x in [getattr(me, "first_name", ""), getattr(me, "last_name", "")] if x)
        print(f"\n✅ موفق! وارد حساب «{name}» (id={getattr(me, 'id', '?')}) شدید.")
        print(f"فایل session ساخته شد: {cfg.session_file()}")
        print("حالا می‌توانید bot.py را اجرا کنید: python bot.py")
        return 0
    finally:
        await client.disconnect()


def main() -> None:
    try:
        raise SystemExit(asyncio.run(_login()))
    except KeyboardInterrupt:
        print("\nلغو شد.", file=sys.stderr)
        raise SystemExit(130)


if __name__ == "__main__":
    main()
