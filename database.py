"""SQLite storage for daily user quotas and aggregate statistics."""

from __future__ import annotations

import sqlite3
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import config


def _db_path() -> Path:
    return config.get_config().bot_db_path()


def _today() -> str:
    tz_name = config.get_config().timezone or "UTC"
    try:
        tz = ZoneInfo(tz_name)
        return datetime.now(tz).date().isoformat()
    except ZoneInfoNotFoundError:
        return datetime.now().date().isoformat()


def _connect() -> sqlite3.Connection:
    path = _db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=15.0)
    conn.execute("PRAGMA busy_timeout = 15000")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    return conn


def init_db() -> None:
    with _connect() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS usage (
                user_id INTEGER NOT NULL,
                day TEXT NOT NULL,
                count INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (user_id, day)
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_usage_day ON usage(day)")
        conn.commit()


def get_usage(user_id: int, day: str | None = None) -> int:
    init_db()
    uid = int(user_id)
    d = day or _today()
    with _connect() as conn:
        row = conn.execute(
            "SELECT count FROM usage WHERE user_id = ? AND day = ?", (uid, d)
        ).fetchone()
    return int(row[0]) if row else 0


def try_consume(
    user_id: int,
    amount: int = 1,
    limit: int | None = None,
    *,
    day: str | None = None,
) -> bool:
    """Atomically consume quota; returns False instead of exceeding a positive limit.

    ``limit <= 0`` means unlimited (usage is still recorded for statistics).
    """
    if user_id is None or int(user_id) <= 0:
        return False
    uid = int(user_id)
    amt = max(1, int(amount))
    lim = int(config.get_config().daily_limit if limit is None else limit)
    d = day or _today()

    init_db()
    conn = _connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT count FROM usage WHERE user_id = ? AND day = ?", (uid, d)
        ).fetchone()
        current = int(row[0]) if row else 0
        if lim > 0 and current + amt > lim:
            conn.rollback()
            return False
        conn.execute(
            """
            INSERT INTO usage (user_id, day, count) VALUES (?, ?, ?)
            ON CONFLICT(user_id, day) DO UPDATE SET count = count + excluded.count
            """,
            (uid, d, amt),
        )
        conn.commit()
        return True
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def get_quota(user_id: int, *, limit: int | None = None) -> dict:
    lim = int(config.get_config().daily_limit if limit is None else limit)
    used = get_usage(user_id)
    return {
        "used": used,
        "limit": lim,
        "remaining": max(0, lim - used) if lim > 0 else None,
        "unlimited": lim <= 0,
    }


def remaining(user_id: int, *, limit: int | None = None) -> int | None:
    return get_quota(user_id, limit=limit)["remaining"]


def stats(*, day: str | None = None) -> dict:
    init_db()
    d = day or _today()
    with _connect() as conn:
        total_users = conn.execute(
            "SELECT COUNT(DISTINCT user_id) FROM usage"
        ).fetchone()[0]
        active_today = conn.execute(
            "SELECT COUNT(*) FROM usage WHERE day = ? AND count > 0", (d,)
        ).fetchone()[0]
        queries_today = conn.execute(
            "SELECT COALESCE(SUM(count), 0) FROM usage WHERE day = ?", (d,)
        ).fetchone()[0]
        queries_total = conn.execute(
            "SELECT COALESCE(SUM(count), 0) FROM usage"
        ).fetchone()[0]
    return {
        "total_users": int(total_users or 0),
        "active_today": int(active_today or 0),
        "queries_today": int(queries_today or 0),
        "queries_total": int(queries_total or 0),
        "day": d,
    }
