from __future__ import annotations

import asyncio

import pytest
from aiogram.filters import CommandObject

import bot
import database
import dbsearch
import lookup


def test_nine_message_handlers_registered_without_token():
    assert len(bot.dp.message.handlers) == 9


def test_create_bot_requires_token(isolated_cfg):
    isolated_cfg.bot_token = ""
    with pytest.raises(RuntimeError):
        bot.create_bot()
    b = bot.create_bot("123456789:AAExampleToken_1234567890-abcdefgh")
    asyncio.run(b.session.close())


def test_full_report_with_disabled_telegram_and_local_db(seeded):
    rep = asyncio.run(bot.full_report(seeded[0]["local"]))
    assert "اطلاعات آفلاین" in rep["text"]
    assert "دیتابیس محلی" in rep["text"]
    assert "بررسی تلگرام غیرفعال" in rep["text"]
    assert rep["info"]["line_type"] == "mobile"
    assert len(rep["db_results"]) >= 1
    assert rep["contact"] is None


def test_full_report_contact_card_and_html_escaping(seeded, make_msg, monkeypatch):
    canonical = seeded[0]["local"]

    async def fake_find(q):
        return {
            "status": "found",
            "found": True,
            "user_id": 777,
            "first_name": "<script>alert(1)</script>",
            "last_name": "Test",
            "username": "safe_handle",
            "phone_display": "+989123456789",
        }

    monkeypatch.setattr(lookup, "find", fake_find)
    m = make_msg(text=canonical)
    rep = asyncio.run(bot.send_full_report(m, canonical))
    assert rep["contact"] is not None
    assert "<script>" not in rep["text"] and "&lt;script&gt;" in rep["text"]
    assert len(m.sent_texts) >= 1 and len(m.contact_cards) == 1
    assert m.contact_cards[0]["phone_number"].startswith("+98")


def test_single_message_routing_and_quota(make_msg, isolated_cfg, monkeypatch):
    calls = {"report": 0, "text": 0}

    async def fake_send(message, phone):
        calls["report"] += 1
        await message.answer(f"report:{phone}")

    def fake_text(q):
        calls["text"] += 1
        return []

    monkeypatch.setattr(bot, "send_full_report", fake_send)
    monkeypatch.setattr(dbsearch, "search_text", fake_text)
    monkeypatch.setattr(bot, "_check_access", lambda m, enforce_private=True: asyncio.sleep(0, result=True))

    isolated_cfg.daily_limit = 2
    # Phone -> full report, Persian digits -> full report, plain text -> local search
    asyncio.run(bot.handle_message(make_msg("09123456789", user_id=50)))
    asyncio.run(bot.handle_message(make_msg("۰۹۱۲۳۴۵۶۷۸۹", user_id=50)))
    assert calls["report"] == 2 and calls["text"] == 0

    # Quota exhausted now (limit 2) for user 50.
    m3 = make_msg("علی رضایی", user_id=50)
    asyncio.run(bot.handle_message(m3))
    assert calls["text"] == 0 and "سهمیه" in m3.sent_texts[-1]

    # Another user still has quota for text search.
    asyncio.run(bot.handle_message(make_msg("علی رضایی", user_id=51)))
    assert calls["text"] == 1


def test_batch_consumes_per_number_and_stops_at_quota(make_msg, isolated_cfg, monkeypatch):
    isolated_cfg.daily_limit = 2
    isolated_cfg.batch_max = 10
    isolated_cfg.batch_delay = 0.0
    monkeypatch.setattr(bot, "_check_access", lambda m, enforce_private=True: asyncio.sleep(0, result=True))
    monkeypatch.setattr(dbsearch, "search_phone", lambda q: [])
    seen = []

    async def fake_lookup(q):
        seen.append(q)
        return {"status": "disabled", "available": False}

    monkeypatch.setattr(lookup, "find", fake_lookup)
    text = "09123450001\n09123450002\n09123450003\n09123450004"
    m = make_msg(text, user_id=42)
    asyncio.run(bot.handle_message(m))

    assert len(seen) == 2  # only 2 numbers actually looked up!
    assert database.get_usage(42) == 2
    assert any("سهمیه" in s for s in m.sent_texts)


def test_batch_respects_batch_max(make_msg, isolated_cfg, monkeypatch):
    isolated_cfg.daily_limit = 50
    isolated_cfg.batch_max = 2
    monkeypatch.setattr(bot, "_check_access", lambda m, enforce_private=True: asyncio.sleep(0, result=True))
    monkeypatch.setattr(dbsearch, "search_phone", lambda q: [])
    seen = []

    async def fake_lookup(q):
        seen.append(q)
        return {"status": "disabled"}

    monkeypatch.setattr(lookup, "find", fake_lookup)
    m = make_msg("09123450001\n09123450002\n09123450003\n09123450004", user_id=43)
    asyncio.run(bot.handle_message(m))
    assert len(seen) == 2
    assert any("باقی ماند" in s for s in m.sent_texts)


def test_group_privacy_and_allowlist(make_msg, isolated_cfg, monkeypatch):
    group_m = make_msg("علی رضایی", user_id=77, chat_type="group")
    asyncio.run(bot.handle_message(group_m))
    assert any("حریم خصوصی" in s or "گروه" in s for s in group_m.sent_texts)

    # Explicit allowlist enforcement.
    isolated_cfg.allowed_user_ids = {555}
    priv = make_msg("09123456789", user_id=77, chat_type="private")
    asyncio.run(bot.handle_message(priv))
    assert any("مجاز" in s for s in priv.sent_texts)

    # Admin is implicitly allowed even if allowlist set.
    async def fake_full(message, phone):
        await message.answer("ok-admin")

    monkeypatch.setattr(bot, "send_full_report", fake_full)
    adm = make_msg("09123456789", user_id=9001, chat_type="private")
    asyncio.run(bot.handle_message(adm))
    assert adm.sent_texts == ["ok-admin"]


def test_admin_only_commands_and_rebuild(make_msg, isolated_cfg, monkeypatch):
    non_admin = make_msg("/stats", user_id=123)
    asyncio.run(bot.cmd_stats(non_admin))
    assert any("ادمین" in s for s in non_admin.sent_texts)

    calls = {}

    def fake_rebuild(full=False, progress=None):
        calls["full"] = full
        if progress:
            progress("نیمهٔ راه...")
        return {
            "files_indexed": 1,
            "files_skipped": 2,
            "files_removed": 0,
            "total_rows": 123,
            "duration": 0.1,
            "errors": [],
        }

    monkeypatch.setattr(dbsearch, "rebuild", fake_rebuild)
    m = make_msg("/rebuild full", user_id=9001)
    asyncio.run(bot.cmd_rebuild(m, CommandObject(command="rebuild", args="full")))
    assert calls["full"] is True
    assert any("انجام شد" in e or "123" in e for e in m.edited)


def test_stats_dbstatus_status_and_check_find_arguments(make_msg, isolated_cfg, seeded):
    adm_stats = make_msg(user_id=9001)
    asyncio.run(bot.cmd_stats(adm_stats))
    assert "آمار" in adm_stats.sent_texts[0]

    adm_db = make_msg(user_id=9001)
    asyncio.run(bot.cmd_dbstatus(adm_db))
    assert "ردیف" in adm_db.sent_texts[0]

    st_msg = make_msg(user_id=77)
    asyncio.run(bot.cmd_status(st_msg))
    assert "باقی‌مانده" in st_msg.sent_texts[0]

    noarg = make_msg("/check")
    asyncio.run(bot.cmd_check(noarg, CommandObject(command="check", args=None)))
    assert any("نحوه" in s for s in noarg.sent_texts)

    f_noarg = make_msg("/find")
    asyncio.run(bot.cmd_find(f_noarg, CommandObject(command="find", args=None)))
    assert any("نحوه" in s for s in f_noarg.sent_texts)

    f_ok = make_msg("/find")
    asyncio.run(bot.cmd_find(f_ok, CommandObject(command="find", args=seeded[0]["email"])))
    assert any("نتایج جستجو" in s or "ایمیل" in s or seeded[0]["email"] in s for s in f_ok.sent_texts)


def test_start_help_and_nontext(make_msg):
    s = make_msg()
    asyncio.run(bot.cmd_start(s))
    h = make_msg()
    asyncio.run(bot.cmd_help(h))
    nt = make_msg(text=None)
    asyncio.run(bot.handle_message(nt))
    assert s.sent_texts and h.sent_texts and nt.sent_texts
