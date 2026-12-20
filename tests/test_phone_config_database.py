from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor


import config
import database
import phoneinfo


def test_normalize_all_iranian_formats_to_same_key():
    expected = "989123456789"
    for raw in (
        "09123456789",
        "+989123456789",
        "00989123456789",
        "989123456789",
        "9123456789",
        "۰۹۱۲۳۴۵۶۷۸۹",
        "٠٩١٢٣٤٥٦٧٨٩",
        "+98 (912) 345-6789",
        "tel:+989123456789",
        9123456789,
        9123456789.0,
    ):
        assert phoneinfo.normalize_phone(raw) == expected, raw


def test_normalize_rejects_non_phone_strings():
    for bad in ("", "hello", "ali@example.com", "abc09123456789", "12345", "12.5", None, True):
        assert phoneinfo.normalize_phone(bad) == ""


def test_looks_like_phone_routing():
    assert phoneinfo.looks_like_phone("09123456789")
    assert phoneinfo.looks_like_phone("+98 912 345 6789")
    assert phoneinfo.looks_like_phone("۰۹۱۲۳۴۵۶۷۸۹")
    assert not phoneinfo.looks_like_phone("علی رضایی")
    assert not phoneinfo.looks_like_phone("alice@example.com")
    assert not phoneinfo.looks_like_phone("تهران")


def test_phoneinfo_offline_fields():
    info = phoneinfo.get_info("09123456789")
    assert info["parsed"] is True
    assert info["valid"] is True
    assert info["e164"] == "+989123456789"
    assert info["country"] == "ایران"
    assert info["line_type"] == "mobile"
    assert info["type"] == "موبایل"
    assert info["carrier"] and info["carrier"] != ""


def test_phoneinfo_prefix_fallback_and_invalid(monkeypatch):
    monkeypatch.setattr(phoneinfo.carrier, "name_for_number", lambda *a, **k: "")
    info = phoneinfo.get_info("+989123456789")
    assert info["carrier_source"] == "prefix"
    assert "همراه اول" in info["carrier"]
    assert "پیش‌شماره" in info["note"]

    bad = phoneinfo.get_info("not a phone <script>")
    assert bad["valid"] is False
    assert isinstance(bad["note"], str)


def test_config_from_env_values(monkeypatch):
    env = {
        "BOT_TOKEN": "123:abc",
        "API_ID": "98765",
        "API_HASH": "hashvalue",
        "ADMIN_IDS": "12, 34, bad",
        "ALLOWED_USER_IDS": "55; 66",
        "DAILY_LIMIT": "77",
        "BATCH_MAX": "8",
        "BATCH_DELAY": "0.5",
        "ALLOW_GROUP_QUERIES": "yes",
        "ADMIN_UNLIMITED": "false",
        "DEFAULT_REGION": "gb",
    }
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    c = config.Config.from_env(load_env=False)
    assert c.bot_token == "123:abc"
    assert c.api_id == 98765 and c.api_hash == "hashvalue"
    assert c.admin_ids == {12, 34}
    assert c.allowed_user_ids == {55, 66}
    assert c.daily_limit == 77 and c.batch_max == 8 and c.batch_delay == 0.5
    assert c.allow_group_queries is True and c.admin_unlimited is False
    assert c.default_region == "GB"


def test_config_session_suffix_handling(tmp_path):
    c = config.Config(session_name=str(tmp_path / "my.session"))
    assert str(c.session_base()).endswith("my") and not str(c.session_base()).endswith("my.session.session")
    assert c.session_file().name == "my.session"


def test_daily_quota_limit_and_days(isolated_cfg):
    database.init_db()
    assert database.try_consume(10, day="2026-12-19") is True
    assert database.try_consume(10, day="2026-12-19") is True
    assert database.try_consume(10, day="2026-12-19") is True
    assert database.try_consume(10, day="2026-12-19") is True
    assert database.try_consume(10, day="2026-12-19") is True
    # Default daily limit in isolated fixture is 5.
    assert database.try_consume(10, day="2026-12-19") is False
    # Different day and different user still have quota.
    assert database.try_consume(10, day="2026-12-20") is True
    assert database.try_consume(20, day="2026-12-19") is True
    assert database.get_usage(10, day="2026-12-19") == 5


def test_unlimited_quota_still_records_stats(isolated_cfg):
    assert database.try_consume(77, limit=0, day="2026-01-02") is True
    assert database.try_consume(77, limit=0, day="2026-01-02") is True
    q = database.get_quota(77, limit=0)
    assert q["unlimited"] is True and q["remaining"] is None
    st = database.stats(day="2026-01-02")
    assert st["queries_total"] >= 2 and st["queries_today"] == 2 and st["total_users"] >= 1


def test_concurrent_consumption_never_exceeds_limit(isolated_cfg):
    limit = 15
    with ThreadPoolExecutor(max_workers=12) as pool:
        outcomes = list(
            pool.map(lambda _: database.try_consume(555, limit=limit), range(60))
        )
    assert sum(1 for ok in outcomes if ok) == limit
    assert database.get_usage(555) == limit
