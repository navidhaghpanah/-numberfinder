"""Tests that empty vs. populated local DBs are clearly distinguished in bot replies and logs."""

from __future__ import annotations

import asyncio
import logging

import bot
import dbsearch
import extract_data
import lookup
from scripts.make_samples import generate_samples


def test_indexed_counts_tracks_index_size(isolated_cfg) -> None:
    assert dbsearch.indexed_counts() == (0, 0)
    generate_samples(isolated_cfg.db_dir_path())
    dbsearch.rebuild(full=True)
    rows, files = dbsearch.indexed_counts()
    st = dbsearch.status()
    assert rows == st["total_rows"] and rows > 0
    assert files == st["files"] and files > 0


def test_full_report_distinguishes_empty_db_from_not_found(isolated_cfg) -> None:
    # Index is not built yet (0 rows): bot must say DB is empty and explain /rebuild.
    rep_empty = asyncio.run(bot.full_report("09121234567"))
    assert rep_empty["db_results"] == []
    txt_empty = rep_empty["text"]
    assert "دیتابیس محلی" in txt_empty
    assert "خالی است" in txt_empty
    assert "0 ردیف" in txt_empty
    assert "/rebuild" in txt_empty
    assert "/dbstatus" in txt_empty

    # Populate local DB with sample data, then query a phone NOT in the samples.
    generate_samples(isolated_cfg.db_dir_path())
    dbsearch.rebuild(full=True)
    rows, _ = dbsearch.indexed_counts()
    assert rows > 0

    rep_nf = asyncio.run(bot.full_report("09128887766"))
    assert rep_nf["db_results"] == []
    txt_nf = rep_nf["text"]
    assert "پیدا نشد" in txt_nf
    assert f"{rows:,}" in txt_nf
    assert "خالی است" not in txt_nf


def test_format_search_results_distinguishes_empty_db(isolated_cfg) -> None:
    txt_empty = bot.format_search_results([], "someone@example.com")
    assert "دیتابیس محلی" in txt_empty
    assert "0 ردیف" in txt_empty
    assert "/rebuild" in txt_empty

    generate_samples(isolated_cfg.db_dir_path())
    dbsearch.rebuild(full=True)
    txt_nf = bot.format_search_results([], "nonexistent_person_xyz_12345@example.com")
    assert "در دیتابیس محلی نتیجه‌ای پیدا نشد." in txt_nf
    assert "0 ردیف داده" not in txt_nf


def test_lookup_warmup_logs_english_reason_for_disabled_lookup(isolated_cfg, monkeypatch, caplog) -> None:
    monkeypatch.setattr(lookup.lookup_service, "_check_credentials", True)
    with caplog.at_level(logging.INFO, logger=lookup.__name__):
        asyncio.run(lookup.warmup())
    joined = "\n".join(r.getMessage() for r in caplog.records)
    assert "Telegram lookup is disabled (API_ID/API_HASH not set in .env); bot continues without it." in joined
    assert joined.isascii()


def test_extract_data_main_warns_when_empty_and_indexes_dir_argument(isolated_cfg, capsys) -> None:
    empty_dir = isolated_cfg.db_dir_path() / "empty_sub"
    empty_dir.mkdir(parents=True)

    rc = extract_data.main(["--dir", str(empty_dir)])
    out = capsys.readouterr().out
    assert rc == 0
    assert "Your local search database is EMPTY (0 rows indexed)" in out
    assert out.isascii()

    # --dir points to another folder holding data; index must scan THAT folder.
    full_dir = isolated_cfg.db_dir_path() / "full_sub"
    full_dir.mkdir(parents=True)
    (full_dir / "people.csv").write_text("phone,name\n09121112222,Ali\n", encoding="utf-8")

    rc2 = extract_data.main(["--dir", str(full_dir)])
    out2 = capsys.readouterr().out
    assert rc2 == 0
    assert "Index ready:" in out2
    assert "Your local search database is EMPTY" not in out2, out2
    assert dbsearch.search_phone("09121112222"), "Expected data from --dir to be indexed and searchable"
