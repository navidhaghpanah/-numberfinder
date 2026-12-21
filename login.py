"""One-time interactive Telethon login to create ``SESSION_NAME.session``.

Run this locally or on the VPS terminal (never inside a non-interactive bot loop):
    python login.py

Use a secondary Telegram account.  The resulting .session file is equivalent to a
login credential and is ignored by git.  All terminal prompts are in English.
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
            "Error: API_ID and API_HASH are not set in .env.\n"
            "Get them from https://my.telegram.org and put them in .env:\n"
            "  cp .env.example .env\n"
            "Then set API_ID and API_HASH.",
            file=sys.stderr,
        )
        return 2

    sb = session_base or cfg.session_base()
    sb.parent.mkdir(parents=True, exist_ok=True)
    client = TelegramClient(str(sb), int(cfg.api_id), cfg.api_hash)

    print("=" * 62)
    print("Create a Telegram session for the optional 'Check Telegram' feature")
    print("Strongly recommended: use a secondary Telegram account only.")
    print("The .session file is like a password - never upload or share it.")
    print("=" * 62)

    await client.connect()
    try:
        if await client.is_user_authorized():
            me = await client.get_me()
            name = " ".join(x for x in [getattr(me, "first_name", ""), getattr(me, "last_name", "")] if x)
            print(f"This session is already active: {name} (id={getattr(me, 'id', '?')})")
            print(f"Ready file: {cfg.session_file().name}")
            return 0

        phone = input("Secondary account phone with country code (e.g. +98912xxxxxxx): ").strip()
        phone = phone.replace(" ", "")
        if not phone.startswith("+"):
            print("Please enter the phone with '+' and country code (e.g. +98912...).", file=sys.stderr)
            return 1

        try:
            sent = await client.send_code_request(phone)
        except PhoneNumberInvalidError:
            print("The phone number entered is not valid for Telegram.", file=sys.stderr)
            return 1
        except PhoneNumberBannedError:
            print("This phone number is banned by Telegram.", file=sys.stderr)
            return 1
        except FloodWaitError as exc:
            print(f"Telegram rate limit: try again in {exc.seconds} seconds.", file=sys.stderr)
            return 1

        print("Login code sent to your Telegram account.")
        for _ in range(3):
            code = input("Login code (no spaces): ").strip().replace(" ", "").replace("-", "")
            try:
                await client.sign_in(phone=phone, code=code, phone_code_hash=sent.phone_code_hash)
                break
            except PhoneCodeExpiredError:
                print("Code expired; please run the script again.", file=sys.stderr)
                return 1
            except PhoneCodeInvalidError:
                print("Wrong code; try again.")
            except SessionPasswordNeededError:
                break
        else:
            print("Too many attempts.", file=sys.stderr)
            return 1

        if not await client.is_user_authorized():
            for _ in range(3):
                password = getpass.getpass("Enter 2FA password (hidden): ")
                try:
                    await client.sign_in(password=password)
                    break
                except Exception as exc:  # PasswordHashInvalidError etc.
                    if type(exc).__name__ == "PasswordHashInvalidError":
                        print("Wrong 2FA password; try again.")
                        continue
                    raise
            else:
                print("2FA password not accepted.", file=sys.stderr)
                return 1

        if not await client.is_user_authorized():
            print("Login not completed.", file=sys.stderr)
            return 1

        me = await client.get_me()
        name = " ".join(x for x in [getattr(me, "first_name", ""), getattr(me, "last_name", "")] if x)
        print(f"\n[OK] Logged in successfully as {name} (id={getattr(me, 'id', '?')}).")
        print(f"Session file created: {cfg.session_file()}")
        print("You can now run the bot: python bot.py")
        return 0
    finally:
        await client.disconnect()


def main() -> None:
    try:
        raise SystemExit(asyncio.run(_login()))
    except KeyboardInterrupt:
        print("\nCancelled.", file=sys.stderr)
        raise SystemExit(130)


if __name__ == "__main__":
    main()
