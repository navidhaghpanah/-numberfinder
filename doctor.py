"""Preflight checks and a tiny offline self-test for NumberFinder.

Run:
    python doctor.py                 # checks + offline search engine self-test
    python doctor.py --strict        # non-zero exit code if BOT_TOKEN is missing
    python doctor.py --network       # also test TCP/TLS reachability to api.telegram.org
"""

from __future__ import annotations

import argparse
import csv
import socket
import sqlite3
import ssl
import sys
import tempfile
from pathlib import Path

import config


def main() -> int:
    parser = argparse.ArgumentParser(description="بررسی آمادگی NumberFinder")
    parser.add_argument("--strict", action="store_true")
    parser.add_argument("--network", action="store_true", help="تست اتصال شبکه به api.telegram.org")
    args = parser.parse_args()

    problems: list[str] = []
    warnings: list[str] = []

    print("═══ بررسی NumberFinder (بدون نمایش هیچ توکن یا رمز) ═══\n")

    if sys.version_info >= (3, 11):
        print(f"✅ نسخهٔ Python: {sys.version.split()[0]}")
    else:
        msg = f"Python {sys.version.split()[0]} قدیمی است؛ حداقل Python 3.11 لازم است."
        print("❌", msg)
        problems.append(msg)

    try:
        c = sqlite3.connect(":memory:")
        c.execute("CREATE VIRTUAL TABLE fts_check USING fts5(body)")
        c.close()
        print(f"✅ SQLite ({sqlite3.sqlite_version}) با پشتیبانی FTS5")
    except Exception as exc:
        msg = f"SQLite فاقد FTS5 است: {exc}"
        print("❌", msg)
        problems.append(msg)

    for mod in ("aiogram", "telethon", "phonenumbers", "dotenv", "openpyxl", "aiohttp", "py7zr", "pyzipper", "rarfile", "zstandard"):
        try:
            __import__(mod)
            print(f"✅ بستهٔ وابسته: {mod}")
        except Exception as exc:
            msg = f"بستهٔ {mod} نصب نیست ({exc}) — اجرا کنید: pip install -r requirements.txt"
            print("❌", msg)
            problems.append(msg)

    # Self-test of search engine in an isolated temporary folder (never touches real data).
    try:
        cfg = config.get_config()
        old_dir, old_idx = cfg.db_dir, cfg.db_index
        with tempfile.TemporaryDirectory(prefix="numberfinder-doctor-") as tmp:
            tmp_p = Path(tmp)
            data_p = tmp_p / "data"
            data_p.mkdir()
            with open(data_p / "selftest.csv", "w", encoding="utf-8", newline="") as f:
                w = csv.writer(f)
                w.writerow(["phone", "name", "email"])
                w.writerow(["09123456789", "تست دکتر", "doctor@example.com"])
            try:
                cfg.db_dir = str(data_p)
                cfg.db_index = str(tmp_p / "idx" / "localindex.db")
                import dbsearch

                res = dbsearch.rebuild(full=True)
                found = dbsearch.search_phone("۰۹۱۲۳۴۵۶۷۸۹")
                found_email = dbsearch.search_text("DOCTOR@example.com")
                ok = res.get("total_rows") == 1 and bool(found) and bool(found_email)
            finally:
                cfg.db_dir, cfg.db_index = old_dir, old_idx
        if ok:
            print("✅ تست داخلی موتور ایندکس و جستجو (شماره فارسی/انگلیسی و ایمیل): موفق")
        else:
            raise RuntimeError("self-test search mismatch")
    except Exception as exc:
        msg = f"تست داخلی موتور جستجو ناموفق بود: {type(exc).__name__}: {exc}"
        print("❌", msg)
        problems.append(msg)

    cfg = config.get_config()
    data_dir = cfg.db_dir_path()
    data_dir.mkdir(parents=True, exist_ok=True)
    print(f"✅ پوشهٔ دیتا آماده است: {data_dir}")

    import shutil as _shutil

    import extract_data as _ex

    arc_count = len(_ex.find_archives(data_dir))
    tools_found = [t for t in ("unrar", "unar", "7z", "7zz", "bsdtar") if _shutil.which(t)]
    state_txt = "فعال" if getattr(cfg, "auto_extract", True) else "غیرفعال"
    print(f"ℹ️ استخراج خودکار آرشیوها (AUTO_EXTRACT): {state_txt} — آرشیوهای موجود داخل پوشهٔ داده: {arc_count}")
    if tools_found:
        print("✅ ابزار استخراج سیستمی برای rar/zip/7z پیدا شد:", ", ".join(tools_found))
    else:
        print("ℹ️ برای .zip و .7z و .tar.* نیاز به ابزار سیستمی نیست؛ برای .rar اگر ندارید install.sh یا apt install unrar را اجرا کنید.")
    print("ℹ️ فرمت‌های فشردهٔ پشتیبانی‌شده: .zip, .rar (.part1.rar), .7z, .tar, .tar.gz/.tgz, .tar.bz2, .tar.xz, .tar.zst, .gz, .bz2, .xz, .zst")

    print("\n── تنظیمات اجرای تلگرام ──")
    if cfg.bot_token:
        print("✅ BOT_TOKEN تنظیم شده است (مقدارش نمایش داده نمی‌شود).")
    else:
        msg = "BOT_TOKEN خالی است — برای اجرای bot.py از @BotFather بگیرید و در .env بگذارید."
        print("⚠️", msg)
        warnings.append(msg)

    if cfg.api_id and cfg.api_hash:
        print("✅ API_ID و API_HASH تنظیم شده‌اند (چک تلگرام قابل فعال‌سازی است).")
        session_p = cfg.session_file()
        if session_p.exists():
            print("✅ فایل session وجود دارد (python login.py لازم نیست مگر اینکه منقضی شده باشد).")
        else:
            msg = "فایل session هنوز ساخته نشده — یک بار با حساب فرعی: python login.py"
            print("⚠️", msg)
            warnings.append(msg)
    else:
        msg = "API_ID/API_HASH خالی است؛ بخش «چک تلگرام» غیرفعال است ولی اطلاعات شماره و جستجوی دیتابیس کار می‌کند."
        print("ℹ️", msg)

    if cfg.admin_ids:
        print(f"✅ تعداد ادمین‌های تعریف‌شده در ADMIN_IDS: {len(cfg.admin_ids)}")
    else:
        msg = "ADMIN_IDS خالی است — دستورات /stats، /dbstatus و /rebuild برای کسی قابل استفاده نیست."
        print("⚠️", msg)
        warnings.append(msg)

    real_like_sources = [p for p in data_dir.iterdir() if p.is_file() and not p.name.startswith(".")] if data_dir.exists() else []
    if real_like_sources and not cfg.allowed_user_ids and not cfg.allow_group_queries:
        print(
            "⚠️ هشدار حریم خصوصی: در پوشه data فایل داده وجود دارد و ALLOWED_USER_IDS خالی است؛ "
            "هر کسی در تلگرام بتواند به ربات پیام دهد می‌تواند در آن فایل‌ها جستجو کند. "
            "برای دیتای شخصی ALLOWED_USER_IDS را تنظیم کنید."
        )

    if args.network:
        print("\n── تست شبکه ──")
        try:
            raw = socket.create_connection(("api.telegram.org", 443), timeout=8)
            with raw:
                ctx = ssl.create_default_context()
                with ctx.wrap_socket(raw, server_hostname="api.telegram.org"):
                    pass
            print("✅ دسترسی TLS به api.telegram.org:443 برقرار است.")
        except Exception as exc:
            msg = f"دسترسی به api.telegram.org برقرار نشد ({type(exc).__name__}). این محیط ممکن است خروجی شبکه تلگرام را مسدود کرده باشد."
            print("❌", msg)
            problems.append(msg)

    print("\n── جمع‌بندی ──")
    print(f"مشکلات فنی/اجرای محلی: {len(problems)} | موارد تکمیلی (برای اجرای کامل در تلگرام): {len(warnings)}")
    if problems:
        return 1
    if args.strict and warnings:
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
