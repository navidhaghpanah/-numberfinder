"""Preflight checks and a tiny offline self-test for NumberFinder.

Run:
    python doctor.py                 # checks + offline search engine self-test
    python doctor.py --strict        # non-zero exit code if BOT_TOKEN is missing
    python doctor.py --network       # also test TCP/TLS reachability to api.telegram.org

All terminal output is plain English (ASCII, LTR).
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
    parser = argparse.ArgumentParser(description="NumberFinder preflight and offline self-test")
    parser.add_argument("--strict", action="store_true")
    parser.add_argument("--network", action="store_true", help="Also test TCP/TLS connection to api.telegram.org")
    args = parser.parse_args()

    problems: list[str] = []
    warnings: list[str] = []

    print("=== NumberFinder Preflight Check (never prints tokens or passwords) ===\n")

    if sys.version_info >= (3, 10):
        print(f"[OK] Python version: {sys.version.split()[0]}")
    else:
        msg = f"Python {sys.version.split()[0]} is too old; Python 3.10+ is required."
        print("[FAIL]", msg)
        problems.append(msg)

    try:
        c = sqlite3.connect(":memory:")
        c.execute("CREATE VIRTUAL TABLE fts_check USING fts5(body)")
        c.close()
        print(f"[OK] SQLite ({sqlite3.sqlite_version}) with FTS5 support")
    except Exception as exc:
        msg = f"SQLite lacks FTS5 support: {exc}"
        print("[FAIL]", msg)
        problems.append(msg)

    for mod in ("aiogram", "telethon", "phonenumbers", "dotenv", "openpyxl", "aiohttp", "py7zr", "pyzipper", "rarfile", "zstandard"):
        try:
            __import__(mod)
            print(f"[OK] Dependency: {mod}")
        except Exception as exc:
            msg = f"Missing package {mod} ({exc}) - run: pip install -r requirements.txt"
            print("[FAIL]", msg)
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
                w.writerow(["09123456789", "Doctor Test", "doctor@example.com"])
            try:
                cfg.db_dir = str(data_p)
                cfg.db_index = str(tmp_p / "idx" / "localindex.db")
                import dbsearch

                res = dbsearch.rebuild(full=True)
                found = dbsearch.search_phone("09123456789")
                found_email = dbsearch.search_text("DOCTOR@example.com")
                ok = res.get("total_rows") == 1 and bool(found) and bool(found_email)
            finally:
                cfg.db_dir, cfg.db_index = old_dir, old_idx
        if ok:
            print("[OK] Internal search engine self-test (phone and email): passed")
        else:
            raise RuntimeError("self-test search mismatch")
    except Exception as exc:
        msg = f"Search engine self-test failed: {type(exc).__name__}: {exc}"
        print("[FAIL]", msg)
        problems.append(msg)

    cfg = config.get_config()
    data_dir = cfg.db_dir_path()
    data_dir.mkdir(parents=True, exist_ok=True)
    print(f"[OK] Data folder ready: {data_dir}")

    import shutil as _shutil

    import extract_data as _ex

    arc_count = len(_ex.find_archives(data_dir))
    _ex._ensure_local_tool_paths()
    tools_found = [t for t in ("unrar", "unar", "7z", "7zz", "7za", "bsdtar") if _shutil.which(t)]
    state_txt = "ON" if getattr(cfg, "auto_extract", True) else "OFF"
    print(f"[INFO] Auto-extract archives (AUTO_EXTRACT): {state_txt} - archives currently in data folder: {arc_count}")
    if tools_found:
        print("[OK] Archive extraction tools found:", ", ".join(tools_found))
    else:
        print("[INFO] No external RAR/7z tool found; .zip, .7z and .tar.* still work without it. Run install.sh to get a local 7zz for .rar.")
    print("[INFO] Supported archive formats: .zip, .rar (.part1.rar), .7z (.7z.001 with 7zz/7z), .tar, .tar.gz/.tgz, .tar.bz2, .tar.xz, .tar.zst, .gz, .bz2, .xz, .zst")

    print("\n--- Telegram settings ---")
    if cfg.bot_token:
        print("[OK] BOT_TOKEN is set (value hidden).")
    else:
        msg = "BOT_TOKEN is empty - get one from @BotFather and put it in BOT_TOKEN inside .env."
        print("[WARN]", msg)
        warnings.append(msg)

    if cfg.api_id and cfg.api_hash:
        print("[OK] API_ID and API_HASH are set (Telegram lookup can be enabled).")
        session_p = cfg.session_file()
        if session_p.exists():
            print("[OK] Session file exists (python login.py not needed unless expired).")
        else:
            msg = "Session file not created yet - run once with a secondary account: python login.py"
            print("[WARN]", msg)
            warnings.append(msg)
    else:
        msg = "API_ID/API_HASH are empty; Telegram lookup is off, but phone info and database search work."
        print("[INFO]", msg)

    if cfg.admin_ids:
        print(f"[OK] Admins defined in ADMIN_IDS: {len(cfg.admin_ids)}")
    else:
        msg = "ADMIN_IDS is empty - /stats, /dbstatus and /rebuild commands will not be available."
        print("[WARN]", msg)
        warnings.append(msg)

    real_like_sources = [p for p in data_dir.iterdir() if p.is_file() and not p.name.startswith(".")] if data_dir.exists() else []
    if real_like_sources and not cfg.allowed_user_ids and not cfg.allow_group_queries:
        print(
            "[WARN] Privacy notice: data files exist in the data folder and ALLOWED_USER_IDS is empty; "
            "anyone who can message the bot in Telegram can search them in private chat. "
            "For private data, set ALLOWED_USER_IDS."
        )

    if args.network:
        print("\n--- Network test ---")
        try:
            raw = socket.create_connection(("api.telegram.org", 443), timeout=8)
            with raw:
                ctx = ssl.create_default_context()
                with ctx.wrap_socket(raw, server_hostname="api.telegram.org"):
                    pass
            print("[OK] TLS connection to api.telegram.org:443 succeeded.")
        except Exception as exc:
            msg = f"Could not reach api.telegram.org ({type(exc).__name__}). This server/network may block Telegram."
            print("[FAIL]", msg)
            problems.append(msg)

    print("\n--- Summary ---")
    print(f"Errors/problems: {len(problems)} | Optional warnings (full Telegram features): {len(warnings)}")
    if problems:
        return 1
    if args.strict and warnings:
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
