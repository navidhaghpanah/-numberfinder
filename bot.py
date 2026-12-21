"""Aiogram 3 Telegram bot for phone info, local DB search and Telegram lookup.

Importing this module does not need BOT_TOKEN and registers exactly 9 message
handlers on ``dp`` (start, help, check, find, status, stats, dbstatus, rebuild and
one fallback message handler).
"""

from __future__ import annotations

import asyncio
import html
import logging
import re
import threading
import time
from typing import Any

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandObject
from aiogram.types import BotCommand, Message

import config
import database
import dbsearch
import extract_data
import lookup
import phoneinfo

logger = logging.getLogger(__name__)

dp = Dispatcher()

BOT_COMMANDS = [
    BotCommand(command="start", description="شروع و معرفی ربات"),
    BotCommand(command="help", description="راهنمای کامل و دستورات"),
    BotCommand(command="check", description="بررسی یک شماره"),
    BotCommand(command="find", description="جستجو در دیتابیس محلی"),
    BotCommand(command="status", description="ماندهٔ سهمیهٔ امروز"),
    BotCommand(command="stats", description="آمار کلی (ادمین)"),
    BotCommand(command="dbstatus", description="وضعیت ایندکس دیتابیس (ادمین)"),
    BotCommand(command="rebuild", description="بازسازی ایندکس: /rebuild full (ادمین)"),
]

_META_KEYS = {
    "file",
    "row",
    "source_table",
    "table",
    "sheet",
    "phone",
    "phone2",
    "name",
    "email",
    "fields",
    "match_type",
    "match_label",
    "approximate",
}

_TG_STATUS_FA = {
    "found": "✅ در تلگرام یافت شد",
    "not_found": "❔ با این شماره در تلگرام چیزی پیدا نشد",
    "disabled": "➖ بررسی تلگرام غیرفعال است (API_ID و API_HASH تنظیم نشده)",
    "no_session": "➖ Session کاربری ساخته نشده (ابتدا python login.py را اجرا کنید)",
    "session_unauthorized": "⚠️ Session تلگرام معتبر نیست؛ دوباره python login.py را اجرا کنید",
    "unavailable": "⚠️ اتصال به سرورهای تلگرام ممکن نشد",
    "invalid_number": "⚠️ ساختار شماره برای بررسی در تلگرام معتبر نیست",
    "flood_wait": "⏳ محدودیت موقت تلگرام (FloodWait) — کمی بعد دوباره تلاش کنید",
    "error": "⚠️ خطا در ارتباط با تلگرام برای بررسی شماره",
}

_START_TEXT = (
    "سلام! به ربات بررسی شماره خوش آمدید.\n\n"
    "با این ربات می‌توانید:\n"
    "• اطلاعات آفلاین شماره (کشور، اپراتور بر اساس پیش‌شماره، نوع خط) را ببینید\n"
    "• شماره یا نام/ایمیل را در دیتابیس‌های محلی سرچ کنید\n"
    "• در صورت فعال‌بودن API_ID/API_HASH و session، وضعیت تلگرام را هم ببینید\n\n"
    "فقط یک شماره (مثل <code>0912...</code>) یا نام/ایمیل بفرستید.\n"
    "راهنمای کامل: /help"
)

_HELP_TEXT = (
    "<b>📖 راهنمای دستورات</b>\n"
    "/start — شروع\n"
    "/help — این راهنما\n"
    "/check <code>+98912...</code> — بررسی کامل یک شماره\n"
    "/find <code>عبارت</code> — جستجوی نام/ایمیل در دیتابیس محلی\n"
    "/status — ماندهٔ سهمیهٔ امروز شما\n\n"
    "• ارسال یک شماره (با 0912، +98، 0098 یا ارقام فارسی): گزارش کامل\n"
    "• ارسال چند شماره (هر خط یک عدد): بررسی گروهی تا سقف BATCH_MAX\n"
    "• ارسال نام یا ایمیل: جستجو در فایل‌های دیتابیس داخل پوشه data\n\n"
    "دستورات ادمین (فقط آیدی‌های داخل ADMIN_IDS):\n"
    "/stats — آمار کاربران و جستجوها\n"
    "/dbstatus — وضعیت فایل‌ها و ایندکس\n"
    "/rebuild — به‌روزرسانی تغییرات ایندکس\n"
    "/rebuild full — ساخت کامل ایندکس از صفر\n\n"
    "ℹ️ یافت نشدن شماره در تلگرام لزوماً به معنی نداشتن حساب نیست؛ ممکن است "
    "تنظیمات حریم خصوصی آن کاربر نمایش شماره را محدود کرده باشد."
)

_FORBIDDEN_TEXT = "⛔ این دستور فقط برای ادمین است."
_PRIVATE_ONLY_TEXT = (
    "🔒 برای حفظ حریم خصوصی، جستجو در دیتابیس فقط در چت خصوصی ربات فعال است "
    "(یا ALLOW_GROUP_QUERIES=true)."
)


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def _h(value: object) -> str:
    return html.escape("" if value is None else str(value), quote=False)


def _short(value: object, max_len: int = 120) -> str:
    s = "" if value is None else str(value).replace("\n", " ").strip()
    return s if len(s) <= max_len else s[: max_len - 1] + "…"


def _uid(message: Any) -> int:
    user = getattr(message, "from_user", None)
    return int(getattr(user, "id", 0) or 0)


def _is_admin(user_id: int) -> bool:
    return int(user_id) in (config.get_config().admin_ids or set())


def _effective_limit(user_id: int) -> int:
    cfg = config.get_config()
    if _is_admin(user_id) and cfg.admin_unlimited:
        return 0  # database.py treats <= 0 as unlimited while still counting usage
    return int(cfg.daily_limit)


def _effective_allowed(user_id: int) -> bool:
    cfg = config.get_config()
    allowed = cfg.allowed_user_ids or set()
    if not allowed or _is_admin(user_id):
        return True
    return int(user_id) in allowed


def _is_private(message: Any) -> bool:
    chat = getattr(message, "chat", None)
    ctype = getattr(chat, "type", "private")
    return ctype == "private" or getattr(ctype, "value", "") == "private"


async def _check_access(message: Any, *, enforce_private: bool = True) -> bool:
    uid = _uid(message)
    if not _effective_allowed(uid):
        await message.answer("⛔ شما در فهرست کاربران مجاز این ربات نیستید.")
        return False
    cfg = config.get_config()
    if enforce_private and not cfg.allow_group_queries and not _is_private(message):
        await message.answer(_PRIVATE_ONLY_TEXT)
        return False
    return True


async def _require_admin(message: Any) -> bool:
    if not _is_admin(_uid(message)):
        await message.answer(_FORBIDDEN_TEXT)
        return False
    if not _is_private(message):
        await message.answer("دستورات مدیریتی را در چت خصوصی ربات اجرا کنید.")
        return False
    return True


def _quota_message() -> str:
    cfg = config.get_config()
    return (
        f"⏳ سهمیهٔ امروز شما به پایان رسیده است "
        f"(روزانه {cfg.daily_limit} جستجو).\n"
        "سهمیه در ابتدای روز بعد (به وقت تنظیم‌شده) دوباره فعال می‌شود."
    )


def _consume_one(user_id: int) -> bool:
    if user_id <= 0:
        return True
    return bool(
        database.try_consume(user_id, limit=_effective_limit(user_id))
    )


def _command_args(message: Any, command: CommandObject | None) -> str:
    if command is not None and getattr(command, "args", None) is not None:
        return str(command.args or "").strip()
    text = (getattr(message, "text", None) or "").strip()
    parts = text.split(maxsplit=1)
    return parts[1].strip() if len(parts) == 2 else ""


def extract_message_phones(text: str) -> list[str]:
    """Extract phone entries when user sends multiple phone numbers (one per line/CSV-like)."""
    raw_lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    candidates: list[str] = []
    for ln in raw_lines:
        # Strip simple list prefixes like "1) 0912..." without eating phone digits.
        ln2 = re.sub(r"^\d{1,3}\s*[):]\s*(?=[+0٠-۹])", "", ln)
        if phoneinfo.looks_like_phone(ln2):
            candidates.append(ln2)
            continue
        # Allow comma-separated phones on one line.
        parts = [p.strip() for p in re.split(r"[،,;]+", ln2) if p.strip()]
        if len(parts) > 1 and all(phoneinfo.looks_like_phone(p) for p in parts):
            candidates.extend(parts)
    return candidates


def split_text(text: str, max_len: int = 3800) -> list[str]:
    if len(text) <= max_len:
        return [text]
    chunks: list[str] = []
    current: list[str] = []
    current_len = 0
    for line in text.splitlines():
        line_len = len(line) + 1
        if current and current_len + line_len > max_len:
            chunks.append("\n".join(current))
            current, current_len = [], 0
        # All of our own formatters keep individual lines far below max_len.
        if len(line) > max_len:
            safe_plain = re.sub(r"</?[a-zA-Z/][^>]*>", "", line)
            while safe_plain:
                chunks.append(safe_plain[:max_len])
                safe_plain = safe_plain[max_len:]
            continue
        current.append(line)
        current_len += line_len
    if current:
        chunks.append("\n".join(current))
    return chunks or [""]


# ---------------------------------------------------------------------------
# Report builders (usable without Telegram too)
# ---------------------------------------------------------------------------

def _fields_of(item: dict[str, Any]) -> dict[str, Any]:
    f = item.get("fields")
    if isinstance(f, dict) and f:
        return f
    return {
        k: v for k, v in item.items()
        if k not in _META_KEYS and isinstance(v, (str, int, float)) and str(v) != ""
    }


def _format_result_items(results: list[dict[str, Any]], *, max_items: int = 5) -> list[str]:
    lines: list[str] = []
    for i, item in enumerate(results[:max_items], 1):
        fields = _fields_of(item)
        preferred: list[tuple[str, str]] = []
        used_vals: set[str] = set()

        for key in ("name", "phone", "email"):
            val = fields.get(key) or (item.get(key) if key != "phone" else "")
            # For phone prefer original field value so format is familiar.
            if key == "phone" and isinstance(item.get("fields"), dict):
                val = next(
                    (v for k, v in item["fields"].items() if k in ("phone", "mobile", "شماره", "موبایل")),
                    item.get("phone") or val,
                )
            if val not in (None, "") and str(val) not in used_vals:
                preferred.append((key, str(val)))
                used_vals.add(str(val))

        for k, v in fields.items():
            if len(preferred) >= 5:
                break
            if str(v) not in used_vals and k not in ("name", "phone", "email"):
                preferred.append((str(k), str(v)))
                used_vals.add(str(v))

        label = item.get("match_label") or ""
        approx = " ⚠️" if item.get("approximate") else ""
        head_label = preferred[0][1] if preferred else (item.get("name") or item.get("phone") or "مورد")
        lines.append(f"<b>{i})</b> <b>{_h(_short(head_label, 70))}</b>{approx}")
        segs = []
        for k, v in preferred:
            segs.append(f"{_h(_short(k, 18))}: <code>{_h(_short(v, 80))}</code>")
        for j in range(0, len(segs), 2):
            lines.append("  " + "  •  ".join(segs[j: j + 2]))

        src = _h(_short(item.get("file") or item.get("source") or "", 80))
        row = item.get("row")
        row_txt = f" (ردیف {int(row)})" if isinstance(row, int) and row > 0 else ""
        if label or src:
            tail = f" • {_h(label)}" if label else ""
            lines.append(f"  منبع: <code>{src}</code>{row_txt}{tail}")
    return lines


def format_search_results(results: list[dict[str, Any]], query: str) -> str:
    title = f"🔎 نتایج جستجو برای «{_h(_short(query, 60))}»"
    if not results:
        try:
            total_rows, _ = dbsearch.indexed_counts()
        except Exception:
            total_rows = 0
        if total_rows == 0:
            return (
                f"{title}\n\n"
                "در دیتابیس محلی نتیجه‌ای پیدا نشد؛ زیرا ایندکس محلی فعلاً خالی است (0 ردیف داده).\n"
                "فایل‌های داده (.csv, .txt, .xlsx...) یا آرشیوها (.zip, .rar, .7z) باید در پوشهٔ دادهٔ ربات باشند "
                "تا ادمین با دستور /rebuild آن‌ها را استخراج و ایندکس کند."
            )
        return (
            f"{title}\n\n"
            "در دیتابیس محلی نتیجه‌ای پیدا نشد.\n"
            "💡 برای جستجوی شماره می‌توانید خود شماره را هم بفرستید."
        )
    lines = [title, ""]
    lines.extend(_format_result_items(results, max_items=config.get_config().search_limit))
    return "\n".join(lines)


def _tg_lines(tg: dict[str, Any]) -> tuple[list[str], dict[str, Any] | None]:
    status = tg.get("status")
    if not status:
        if tg.get("found") is True:
            status = "found"
        elif tg.get("found") is False:
            status = "not_found"
        else:
            status = "disabled"
    head = _TG_STATUS_FA.get(status, "⚠️ وضعیت تلگرام نامشخص است")
    lines = [f"<b>تلگرام:</b> {head}"]

    if status == "flood_wait" and tg.get("wait_seconds"):
        lines[-1] += f" (حدود {_h(tg['wait_seconds'])} ثانیه)"

    contact = None
    if status == "found":
        first_name = str(tg.get("first_name") or "")
        last_name = str(tg.get("last_name") or "")
        username = str(tg.get("username") or "")
        uid = tg.get("user_id")
        full = f"{first_name} {last_name}".strip()
        details: list[str] = []
        if full:
            details.append(f"نام: <b>{_h(_short(full, 80))}</b>")
        if username:
            details.append(f"یوزرنیم: @{_h(_short(username, 64))}")
        if uid is not None:
            details.append(f"آیدی عددی: <code>{_h(uid)}</code>")
        if details:
            lines.append(" • ".join(details))

        phone_for_card = tg.get("phone_display") or (
            f"+{str(tg['phone']).lstrip('+')}" if tg.get("phone") else ""
        )
        e164 = phone_for_card or (tg.get("e164") if isinstance(tg.get("e164"), str) else "")
        if not e164:
            e164 = ""
        if e164:
            contact = {
                "phone_number": str(e164),
                "first_name": (first_name or username or "Telegram")[:64],
                "last_name": last_name[:64],
            }
        lines.append("ℹ️ کارت مخاطب به این معنی نیست که مالک آن شماره اجازهٔ تماس عمومی دارد؛ با احترام به حریم خصوصی استفاده کنید.")

    elif status == "not_found":
        lines.append("نکته: ممکن است این شماره در تلگرام باشد ولی تنظیمات حریم خصوصی کاربر نمایش آن را محدود کرده باشد.")

    return lines, contact


async def full_report(phone: str) -> dict[str, Any]:
    """Run offline phone info, local DB search and Telegram lookup concurrently."""
    raw = str(phone or "").strip()
    canon = phoneinfo.normalize_phone(raw)
    query_phone = canon or raw

    info_res, db_res, tg_res = await asyncio.gather(
        asyncio.to_thread(phoneinfo.get_info, raw),
        asyncio.to_thread(dbsearch.search_phone, query_phone),
        lookup.find(canon or raw),
        return_exceptions=True,
    )

    if isinstance(info_res, Exception) or not isinstance(info_res, dict):
        info_res = phoneinfo.get_info(raw)
    if isinstance(db_res, Exception) or not isinstance(db_res, list):
        logger.warning("Local database search failed: %s", db_res if isinstance(db_res, Exception) else type(db_res).__name__)
        db_res = []
    if isinstance(tg_res, Exception):
        tg_res = {"status": "error", "available": True, "found": None}
    elif not isinstance(tg_res, dict):
        if tg_res is True:
            tg_res = {"status": "found", "found": True}
        elif tg_res is False:
            tg_res = {"status": "not_found", "found": False}
        else:
            tg_res = {"status": "disabled", "available": False}

    lines = [
        "📱 <b>گزارش بررسی شماره</b>",
        f"شماره: <code>{_h(tg_res.get('phone_display') or info_res.get('e164') or ('+' + canon if canon else raw))}</code>",
        "",
        "<b>اطلاعات آفلاین شماره:</b>",
    ]
    if info_res.get("parsed") or info_res.get("valid") or info_res.get("country") != "نامشخص":
        lines.append(f"• کشور: {_h(info_res.get('country') or 'نامشخص')}")
        lines.append(f"• اپراتور: {_h(info_res.get('carrier') or 'نامشخص')}")
        lines.append(f"• نوع خط: {_h(info_res.get('type') or info_res.get('type_label') or 'نامشخص')}")
        validity = "معتبر ✅" if info_res.get("valid") else "معتبر تشخیص داده نشد ❗"
        lines.append(f"• وضعیت شماره: {validity}")
        if info_res.get("international"):
            lines.append(f"• فرمت بین‌المللی: <code>{_h(info_res['international'])}</code>")
        if info_res.get("carrier_source") == "prefix":
            lines.append("  (اپراتور از روی پیش‌شماره تخمین زده شده و با انتقال‌پذیری ممکن است فرق کند)")
    else:
        lines.append("• ساختار شماره از نظر phonenumbers کاملاً معتبر نیست (برای جستجو در دیتابیس محلی تلاش شد).")

    lines.append("")
    lines.append(f"<b>دیتابیس محلی ({len(db_res)} نتیجه اول):</b>")
    if db_res:
        lines.extend(_format_result_items(db_res, max_items=config.get_config().search_limit))
    else:
        try:
            total_rows, files_count = await asyncio.to_thread(dbsearch.indexed_counts)
        except Exception:
            total_rows, files_count = 0, 0
        if total_rows == 0:
            logger.warning("Local DB search index is empty (0 rows indexed) while answering a phone query.")
            lines.append(
                "دیتابیس محلی هنوز خالی است (0 ردیف داده در ایندکس نیست)، بنابراین هنوز در فایلی جستجو نشده است.\n"
                "آرشیوهای .zip / .rar / .7z یا فایل‌های .csv / .txt / .xlsx باید در پوشهٔ دادهٔ ربات قرار بگیرند "
                "و سپس ادمین دستور /rebuild را بزند تا استخراج و ایندکس شوند.\n"
                "ادمین می‌تواند مسیر دقیق پوشهٔ داده و وضعیت فایل‌ها را با دستور /dbstatus ببیند."
            )
        else:
            lines.append(
                f"این شماره در دیتابیس محلی پیدا نشد (در {total_rows:,} ردیف از {files_count} فایل جستجو شد)."
            )

    tg_block, contact = _tg_lines(tg_res)
    lines.append("")
    lines.extend(tg_block)
    text = "\n".join(lines)
    return {
        "phone": canon,
        "info": info_res,
        "db_results": db_res,
        "telegram": tg_res,
        "text": text,
        "contact": contact,
    }


async def batch_report(
    phones: list[str],
    user_id: int | None = None,
    *,
    consume_quota: bool = True,
) -> dict[str, Any]:
    """Compact batch report; consumes 1 daily quota per processed number."""
    cfg = config.get_config()
    out_lines: list[str] = []
    processed = 0
    quota_stopped = False
    skipped_quota_failed = 0
    delay = float(cfg.batch_delay)

    for i, phone in enumerate(phones):
        raw = str(phone).strip()
        if not raw:
            continue
        if user_id is not None and consume_quota:
            if not database.try_consume(int(user_id), limit=_effective_limit(int(user_id))):
                quota_stopped = True
                skipped_quota_failed = len(phones) - i
                break

        if processed > 0 and delay > 0:
            await asyncio.sleep(delay)
        processed += 1

        canon = phoneinfo.normalize_phone(raw)
        info = phoneinfo.get_info(raw)
        try:
            db_res, tg_res = await asyncio.gather(
                asyncio.to_thread(dbsearch.search_phone, canon or raw),
                lookup.find(canon or raw),
                return_exceptions=True,
            )
        except Exception:
            db_res, tg_res = [], {}

        tg_dict = tg_res if isinstance(tg_res, dict) else {}
        t_status = tg_dict.get("status") or ("found" if tg_dict.get("found") is True else "not_found")
        tg_short = {
            "found": "✅ یافت شد",
            "not_found": "❔ یافت نشد/خصوصی",
            "disabled": "➖ غیرفعال",
            "no_session": "➖ بدون session",
            "flood_wait": "⏳ FloodWait",
        }.get(t_status, "⚠️ خطا/نامشخص")

        local_count = len(db_res) if isinstance(db_res, list) else 0
        tail_only = bool(local_count and all(r.get("approximate") for r in db_res if isinstance(r, dict)))
        db_short = f"{local_count} مورد" + (" (تقریبی)" if tail_only else "") if local_count else "—"

        disp = info.get("e164") or (f"+{canon}" if canon else raw)
        summary = f"• <code>{_h(disp)}</code> — تلگرام: {tg_short} — دیتابیس: {_h(db_short)}"
        meta_parts = []
        if info.get("type"):
            meta_parts.append(str(info["type"]))
        if info.get("carrier") and info.get("carrier") != "نامشخص":
            meta_parts.append(str(info["carrier"]))
        if meta_parts:
            summary += "\n  " + _h(" • ".join(meta_parts))
        out_lines.append(summary)

    lines = [f"📦 <b>گزارش گروهی</b> ({processed} شماره بررسی شد)", ""]
    lines.extend(out_lines or ["موردی برای بررسی داده نشد."])
    text = "\n".join(lines)
    if skipped_quota_failed:
        text += (
            f"\n\n⏳ به دلیل اتمام سهمیه، {skipped_quota_failed} شمارهٔ باقی‌مانده بررسی نشد."
        )
    return {
        "text": text,
        "processed": processed,
        "remaining_quota_stopped": quota_stopped,
        "unprocessed_count": len(phones) - processed,
    }


async def send_full_report(message: Any, phone: str) -> dict[str, Any]:
    report = await full_report(phone)
    for chunk in split_text(report["text"]):
        await message.answer(chunk)
    if report.get("contact") and hasattr(message, "answer_contact"):
        try:
            await message.answer_contact(**report["contact"])
        except Exception as exc:
            logger.info("Could not send contact card: %s", type(exc).__name__)
    return report


# ---------------------------------------------------------------------------
# Handlers (exactly 9 registered on dp)
# ---------------------------------------------------------------------------

@dp.message(Command("start"))
async def cmd_start(message: Message) -> None:
    await message.answer(_START_TEXT)


@dp.message(Command("help"))
async def cmd_help(message: Message) -> None:
    await message.answer(_HELP_TEXT)


@dp.message(Command("check"))
async def cmd_check(message: Message, command: CommandObject | None = None) -> None:
    if not await _check_access(message, enforce_private=True):
        return
    args = _command_args(message, command)
    if not args:
        await message.answer("نحوهٔ استفاده: /check <code>+98912...</code>")
        return
    many = extract_message_phones(args)
    uid = _uid(message)
    if len(many) >= 2:
        cap = config.get_config().batch_max
        res = await batch_report(many[:cap], user_id=uid)
        txt = res["text"]
        if len(many) > cap:
            txt += f"\n\nℹ️ حداکثر {cap} شماره در هر بار؛ {len(many) - cap} شمارهٔ اضافی رد شد."
        for ch in split_text(txt):
            await message.answer(ch)
        return

    phone = many[0] if len(many) == 1 else args.splitlines()[0].strip()
    if not _consume_one(uid):
        await message.answer(_quota_message())
        return
    await send_full_report(message, phone)


@dp.message(Command("find"))
async def cmd_find(message: Message, command: CommandObject | None = None) -> None:
    if not await _check_access(message, enforce_private=True):
        return
    q = _command_args(message, command)
    if not q and hasattr(message, "reply_to_message"):
        replied = getattr(message, "reply_to_message", None)
        q = (getattr(replied, "text", None) or "").strip()
    if not q:
        await message.answer("نحوهٔ استفاده: /find <code>نام یا ایمیل</code>")
        return
    uid = _uid(message)
    if not _consume_one(uid):
        await message.answer(_quota_message())
        return
    try:
        search_fn = getattr(dbsearch, "search_any", dbsearch.search_text)
        results = await asyncio.to_thread(search_fn, q)
    except Exception:
        results = []
    await message.answer(format_search_results(results, q))


@dp.message(Command("status"))
async def cmd_status(message: Message) -> None:
    uid = _uid(message)
    lim = _effective_limit(uid)
    info = database.get_quota(uid, limit=lim)
    used = info["used"]
    if info["unlimited"]:
        await message.answer(
            f"📊 وضعیت امروز شما:\n• جستجوهای امروز: <b>{used}</b>\n• سقف: نامحدود"
        )
    else:
        await message.answer(
            f"📊 وضعیت امروز شما:\n"
            f"• سقف روزانه: <b>{info['limit']}</b>\n"
            f"• استفاده‌شده: <b>{info['used']}</b>\n"
            f"• باقی‌مانده: <b>{info['remaining']}</b>"
        )


@dp.message(Command("stats"))
async def cmd_stats(message: Message) -> None:
    if not await _require_admin(message):
        return
    st = database.stats()
    try:
        idx = dbsearch.status()
        db_line = f"\n• دیتابیس محلی: {idx.get('total_rows', 0):,} ردیف در {idx.get('files', 0)} فایل ایندکس‌شده"
    except Exception:
        db_line = ""
    await message.answer(
        "📈 <b>آمار کلی ربات</b>\n"
        f"• کاربران کل (دارای جستجو): <b>{st['total_users']}</b>\n"
        f"• کاربران فعال امروز: <b>{st['active_today']}</b>\n"
        f"• جستجوهای امروز: <b>{st['queries_today']}</b>\n"
        f"• مجموع جستجوها: <b>{st['queries_total']}</b>"
        f"{db_line}"
    )


@dp.message(Command("dbstatus"))
async def cmd_dbstatus(message: Message) -> None:
    if not await _require_admin(message):
        return
    try:
        st = await asyncio.to_thread(dbsearch.status)
    except Exception as exc:
        logger.warning("dbstatus command failed: %s", type(exc).__name__)
        await message.answer(
            "⚠️ خواندن وضعیت ایندکس محلی با خطا مواجه شد. "
            "لطفاً چند لحظهٔ دیگر دوباره دستور /dbstatus را بفرستید."
        )
        return
    ready = "✅ آماده" if st.get("ready") else "❌ ساخته نشده یا نیاز به بازسازی"
    last = _h(st.get("last_build") or "—")
    lines = [
        "🗄 <b>وضعیت ایندکس دیتابیس محلی</b>",
        f"• وضعیت: {ready}",
        f"• فایل‌های ورودی در data: <b>{st.get('source_files', 0)}</b>",
        f"• فایل‌های ایندکس‌شده: <b>{st.get('files', 0)}</b>",
        f"• تعداد ردیف‌ها: <b>{st.get('total_rows', 0):,}</b>",
        f"• حجم فایل ایندکس: <b>{st.get('size_mb', 0)}</b> مگابایت",
        f"• آخرین ساخت: <code>{last}</code>",
        f"• پوشه داده: <code>{_h(st.get('db_dir'))}</code>",
        f"• مسیر ایندکس: <code>{_h(st.get('index_path'))}</code>",
        "",
        "برای به‌روزرسانی تغییرات: /rebuild",
    ]
    await message.answer("\n".join(lines))


_rebuild_lock: asyncio.Lock | None = None
_rebuild_lock_loop: asyncio.AbstractEventLoop | None = None


def _get_rebuild_lock() -> asyncio.Lock:
    global _rebuild_lock, _rebuild_lock_loop
    loop = asyncio.get_running_loop()
    if _rebuild_lock is None or _rebuild_lock_loop is not loop:
        _rebuild_lock = asyncio.Lock()
        _rebuild_lock_loop = loop
    return _rebuild_lock


@dp.message(Command("rebuild"))
async def cmd_rebuild(message: Message, command: CommandObject | None = None) -> None:
    if not await _require_admin(message):
        return
    args = _command_args(message, command).lower()
    full = args in {"full", "all", "--full", "کامل", "فول"}

    lock = _get_rebuild_lock()
    if lock.locked():
        await message.answer("یک بازسازی دیگر هم‌اکنون در حال انجام است؛ تا پایان آن صبر کنید.")
        return

    async with lock:
        status_msg = await message.answer(
            "🔄 در حال ساخت کامل ایندکس..." if full else "🔄 در حال بررسی تغییرات فایل‌ها و به‌روزرسانی ایندکس..."
        )
        loop = asyncio.get_running_loop()
        throttle = {"last": 0.0}
        tlock = threading.Lock()
        pending_tasks: set[asyncio.Task] = set()
        finished = False

        async def _safe_edit(txt: str) -> None:
            if finished:
                return
            if status_msg is not None and hasattr(status_msg, "edit_text"):
                try:
                    await status_msg.edit_text(_h(txt)[:3500])
                except Exception:
                    pass

        def on_progress(txt: str) -> None:
            if finished:
                return
            now = time.monotonic()
            with tlock:
                if finished or (now - throttle["last"] < 1.2 and not txt.startswith("پایان")):
                    return
                throttle["last"] = now
            def _schedule() -> None:
                if finished:
                    return
                task = asyncio.create_task(_safe_edit(txt))
                pending_tasks.add(task)
                task.add_done_callback(pending_tasks.discard)
            loop.call_soon_threadsafe(_schedule)

        try:
            ex_sum = await asyncio.to_thread(_run_auto_extract)
            try:
                summary = await asyncio.to_thread(
                    dbsearch.rebuild, full=full, progress=on_progress
                )
            except TypeError as exc:
                if "progress" not in str(exc) and "unexpected keyword" not in str(exc):
                    raise
                summary = await asyncio.to_thread(dbsearch.rebuild, full)
            if not isinstance(summary, dict):
                summary = {"total_rows": 0, "duration": 0, "errors": [], "files_indexed": 0, "files_skipped": 0}
            total_rows = summary.get("total_rows", 0)
            try:
                total_rows_fa = f"{int(total_rows):,}"
            except Exception:
                total_rows_fa = _h(total_rows)

            lines = [
                "✅ بازسازی ایندکس انجام شد.",
                f"• کل ردیف‌های داخل ایندکس: <b>{total_rows_fa}</b>",
                f"• فایل‌های ایندکس‌شده در این اجرا: {summary.get('files_indexed', 0)}",
                f"• فایل‌های بدون تغییر (رد شده): {summary.get('files_skipped', 0)}",
                *(
                    [f"• آرشیوهای استخراج‌شده در این اجرا: {ex_sum.get('extracted', 0)}"]
                    if ex_sum and ex_sum.get("extracted")
                    else []
                ),
                f"• فایل‌های حذف‌شده (پاک‌شده از ایندکس): {summary.get('files_removed', 0)}",
                f"• زمان اجرا: {summary.get('duration', 0)} ثانیه",
            ]
            errs = summary.get("errors") or []
            if errs:
                lines.append(f"⚠️ {len(errs)} مورد خطا/هشدار:")
                for err in list(errs)[:5]:
                    lines.append(f"• {_h(_short(err, 150))}")
            try:
                rows_n = int(total_rows or 0)
            except Exception:
                rows_n = 0
            if rows_n == 0:
                lines.extend([
                    "",
                    "⚠️ ایندکس فعلاً خالی است (0 ردیف). آرشیوهای .zip / .rar / .7z یا فایل‌های داده (.csv, .txt, .xlsx...) "
                    "را در پوشهٔ دادهٔ زیر بگذارید و دوباره دستور /rebuild را بفرستید:",
                    f"<code>{_h(str(config.get_config().db_dir_path()))}</code>",
                ])
            txt = "\n".join(lines)
        except Exception as exc:
            logger.exception("Index rebuild failed")
            txt = f"❌ ساخت ایندکس ناموفق بود: {_h(_short(str(exc), 200))}"

        # Prevent late progress callbacks from overwriting the final summary message.
        finished = True
        if pending_tasks:
            await asyncio.gather(*list(pending_tasks), return_exceptions=True)

        if status_msg is not None and hasattr(status_msg, "edit_text"):
            try:
                await status_msg.edit_text(txt)
                return
            except TelegramBadRequest:
                pass
            except Exception:
                pass
        await message.answer(txt)


@dp.message()
async def handle_message(message: Message) -> None:
    text = (getattr(message, "text", None) or "").strip()
    if not text:
        if await _check_access(message, enforce_private=False):
            await message.answer("لطفاً یک شماره، نام یا ایمیل به صورت متنی بفرستید.")
        return

    if not await _check_access(message, enforce_private=True):
        return

    uid = _uid(message)
    many = extract_message_phones(text)
    if len(many) >= 2:
        cap = config.get_config().batch_max
        selected = many[:cap]
        res = await batch_report(selected, user_id=uid)
        txt = res["text"]
        if len(many) > cap:
            txt += f"\n\nℹ️ حداکثر {cap} شماره در هر پیام پردازش می‌شود؛ {len(many) - cap} مورد باقی ماند."
        for ch in split_text(txt):
            await message.answer(ch)
        return

    phone_candidate = many[0] if len(many) == 1 else text
    if len(many) == 1 or phoneinfo.looks_like_phone(phone_candidate):
        if not _consume_one(uid):
            await message.answer(_quota_message())
            return
        await send_full_report(message, phone_candidate)
        return

    # Plain text (name or email).
    if not _consume_one(uid):
        await message.answer(_quota_message())
        return
    try:
        results = await asyncio.to_thread(dbsearch.search_text, text)
    except Exception:
        results = []
    await message.answer(format_search_results(results, text))


# ---------------------------------------------------------------------------
# Runtime entrypoint
# ---------------------------------------------------------------------------

def create_bot(token: str | None = None) -> Bot:
    tok = token if token is not None else config.get_config().bot_token
    if not tok:
        raise RuntimeError(
            "BOT_TOKEN تنظیم نشده است. فایل .env را از روی .env.example بسازید و "
            "توکن دریافتی از @BotFather را در آن بگذارید."
        )
    return Bot(token=tok, default=DefaultBotProperties(parse_mode=ParseMode.HTML))


def _run_auto_extract(progress=None) -> dict | None:
    """Extract new/changed archives in DB_DIR into DB_DIR when AUTO_EXTRACT is on."""
    cfg = config.get_config()
    if not getattr(cfg, "auto_extract", False):
        return None
    try:
        ex = extract_data.extract_all(progress=progress)
        if ex.get("extracted") or ex.get("failed"):
            logger.info(
                "Archive auto-extract in %s: %s archive(s) extracted (%s files), %s skipped/failed need password.",
                ex.get("data_dir"),
                ex.get("extracted", 0),
                ex.get("files_extracted", 0),
                ex.get("failed", 0),
            )
        return ex
    except Exception as exc:
        logger.warning("Auto-extract of archives failed (continuing with index): %s", exc)
        return None


async def _startup_tasks(bot: Bot) -> None:
    try:
        await bot.set_my_commands(BOT_COMMANDS)
    except Exception as exc:
        logger.warning("Could not register bot commands with Telegram (continuing): %s", type(exc).__name__)

    database.init_db()
    logger.info("Checking archives in %s and updating local database index...", config.get_config().db_dir)
    try:
        await asyncio.to_thread(_run_auto_extract)
        summary = await asyncio.to_thread(dbsearch.rebuild, full=False)
        logger.info(
            "Index ready: %s rows (%s updated, %s unchanged).",
            summary.get("total_rows", 0),
            summary.get("files_indexed", 0),
            summary.get("files_skipped", 0),
        )
    except Exception as exc:
        logger.error("Startup archive extraction / index rebuild failed: %s", exc)

    try:
        await asyncio.wait_for(lookup.warmup(), timeout=25)
    except asyncio.TimeoutError:
        logger.warning("Initial Telegram lookup warmup timed out; bot will continue.")
    except Exception as exc:
        logger.warning("Telegram lookup not activated: %s", type(exc).__name__)


async def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    )
    bot = create_bot()
    try:
        await _startup_tasks(bot)
        logger.info("Bot started polling for Telegram messages.")
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        try:
            await lookup.close()
        finally:
            await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
