from __future__ import annotations

import csv
import json
import os
import shutil
import sqlite3
from pathlib import Path


import config
import dbsearch


def _write_csv(path: Path, rows: list[list], header: list | None = None, delim: str = ","):
    with open(path, "w", encoding="utf-8", newline="") as f:
        w = csv.writer(f, delimiter=delim)
        if header is not None:
            w.writerow(header)
        w.writerows(rows)


def test_seeded_five_formats_and_phone_variants(seeded):
    st = dbsearch.status()
    assert st["ready"] and st["files"] == 5
    rec = seeded[0]
    for query in (rec["local"], rec["plus"], rec["idd"], rec["persian"]):
        res = dbsearch.search_phone(query, limit=50)
        files = {r["file"] for r in res}
        assert files == {
            "contacts.csv",
            "phones.txt",
            "users.jsonl",
            "customers.xlsx",
            "directory.db",
        }, (query, files)
        assert all(r["match_type"] == "phone_exact" and not r["approximate"] for r in res)


def test_committed_example_files_are_valid_and_not_ignored(isolated_cfg, tmp_path):
    import subprocess

    root = Path(__file__).resolve().parents[1]
    src = root / "examples" / "sample_data"
    files = sorted(p for p in src.iterdir() if p.is_file())
    assert {p.suffix for p in files} == {".csv", ".txt", ".jsonl", ".xlsx", ".db"}

    # Make sure git itself sees the SQLite fixture as trackable, not ignored.
    ignored = subprocess.run(
        ["git", "check-ignore", "examples/sample_data/directory.db"],
        cwd=root,
        capture_output=True,
    ).returncode
    assert ignored != 0

    data_dir = isolated_cfg.db_dir_path()
    for p in files:
        shutil.copy2(p, data_dir / p.name)
    dbsearch.rebuild(full=True)
    assert dbsearch.search_phone("+989123456789", 20)


def test_headerless_csv_keeps_first_row_and_infers_columns(isolated_cfg):
    _write_csv(
        isolated_cfg.db_dir_path() / "raw.csv",
        [
            ["09121110001", "Kaveh Test", "kaveh@example.com"],
            ["09121110002", "Nima Test", "nima@example.com"],
        ],
        header=None,
    )
    dbsearch.rebuild(full=True)
    r1 = dbsearch.search_phone("09121110001")
    canon2 = dbsearch.normalize_phone("09121110002")
    r2 = dbsearch.search_phone("+" + canon2)
    assert len(r1) == 1 and len(r2) == 1
    assert r1[0]["name"] == "Kaveh Test"
    assert dbsearch.search_text("kaveh@example.com")[0]["email"] == "kaveh@example.com"
    assert st_count("raw.csv") == 2


def st_count(file_name: str) -> int:
    for fd in dbsearch.status()["file_details"]:
        if fd["file"] == file_name:
            return fd["rows"]
    return 0


def test_tsv_and_txt_header_vs_headerless(isolated_cfg):
    d = isolated_cfg.db_dir_path()
    _write_csv(
        d / "sheet.tsv",
        [["09121112222", "Tsv User", "tsv@example.com"], ["09121113333", "Second User", "s2@example.com"]],
        header=["mobile", "name", "email"],
        delim="\t",
    )
    (d / "nohead.txt").write_text("09123440001\n09123440002\n", encoding="utf-8")
    (d / "withhead.txt").write_text("phone\n09123445555\n", encoding="utf-8")
    s = dbsearch.rebuild(full=True)
    assert not s["errors"]
    assert st_count("sheet.tsv") == 2
    assert st_count("nohead.txt") == 2  # first number was NOT eaten as header
    assert st_count("withhead.txt") == 1  # 'phone' word recognized as header
    assert dbsearch.search_phone("09123456789") == []
    assert dbsearch.search_phone("09123440001")[0]["file"] == "nohead.txt"
    assert dbsearch.search_phone("09121112222")[0]["name"] == "Tsv User"


def test_email_exact_name_normalization_prefix_fts_contains(isolated_cfg):
    d = isolated_cfg.db_dir_path()
    _write_csv(
        d / "people.csv",
        [
            ["09125550101", "علی رضایی", "Ali.R@Example.com", "Physics Teacher"],
            ["09125550102", "علي رضايي دو", "other@example.com", "Chemistry"],
            ["09125550103", "Sara Mohammadi", "sara@example.com", "Physics Researcher"],
            ["09125550104", "Graham Bell", "gb@example.com", "Engineer"],
        ],
        header=["phone", "name", "email", "job"],
    )
    dbsearch.rebuild(full=True)

    em = dbsearch.search_text("  ALI.R@example.com ")
    assert len(em) == 1 and em[0]["match_type"] == "email_exact"

    # Persian/Arabic Yeh & Kaf forms and ZWNJ half-space match spaced names.
    _write_csv(d / "zwnj.csv", [["09125550109", "سارا\u200cحسینی", "z@example.com"]], header=["phone", "name"])
    dbsearch.rebuild()
    assert dbsearch.search_text("سارا حسینی")[0]["match_type"] == "name_exact"
    assert dbsearch.search_text("سارا\u200cحسینی")[0]["match_type"] == "name_exact"

    p = dbsearch.search_text("SAR")
    assert p and all(r["match_type"] == "name_prefix" for r in p)

    # 'Sara' in name + 'Physics' in job, order not in name -> FTS tokens AND.
    fts = dbsearch.search_text("researcher sara")
    assert fts and all(r["match_type"] == "fts" for r in fts)

    # Substring inside a word (not at its start, so prefix & FTS-prefix miss) -> contains fallback.
    cont = dbsearch.search_text("raham")
    assert cont and cont[0]["name"] == "Graham Bell" and cont[0]["match_type"] == "contains"


def test_tail_fallback_label_and_exact_precedence(isolated_cfg):
    d = isolated_cfg.db_dir_path()
    _write_csv(
        d / "p.csv",
        [["09129876543", "Exact Holder"], ["09121110009", "Same Tail 9"]],
        header=["phone", "name"],
    )
    # Build a different international prefix sharing the exact 9-digit tail of 09129876543.
    canon = dbsearch.normalize_phone("09129876543")  # 98912...
    tail9 = canon[-9:]
    assert len(tail9) == 9
    foreign_plus = "+334" + tail9  # 12-digit canonical, same last 9 digits, different number
    assert dbsearch.normalize_phone(foreign_plus) != canon

    dbsearch.rebuild(full=True)
    tail_hits = dbsearch.search_phone(foreign_plus)
    assert tail_hits and all(r["approximate"] and r["match_type"] == "phone_tail" for r in tail_hits)

    # When the queried exact number exists too, exact wins and tail rows are not returned.
    _write_csv(d / "foreign.csv", [[dbsearch.normalize_phone(foreign_plus), "Foreign Exact"]], header=["phone", "name"])
    dbsearch.rebuild()
    exact = dbsearch.search_phone(foreign_plus)
    assert exact and all(not r["approximate"] and r["match_type"] == "phone_exact" for r in exact)
    assert all(r["name"] != "Exact Holder" for r in exact)


def test_username_is_not_name_and_first_last_combinations(isolated_cfg):
    d = isolated_cfg.db_dir_path()
    rows = [
        {"username": "real_person_name_string", "first_name": "Hossein", "last_name": "Sample", "phone": "09126100001"},
        {"firstName": "Camel", "lastName": "Case", "mobile": "09126100002"},
        {"نام": "پریسا", "نام خانوادگی": "پرشین", "شماره همراه": "09126100003", "نام کاربری": "un_name"},
        {"username": "only_username_xyz", "phone": "09126100004"},
    ]
    (d / "u.jsonl").write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
        encoding="utf-8",
    )
    dbsearch.rebuild(full=True)

    a = dbsearch.search_phone("09126100001")[0]
    assert a["name"] == "Hossein Sample"
    b = dbsearch.search_phone("09126100002")[0]
    assert b["name"] == "Camel Case"
    c = dbsearch.search_phone("09126100003")[0]
    assert c["name"] == "پریسا پرشین" and c["name"] != "un_name"
    drow = dbsearch.search_phone("09126100004")[0]
    assert drow["name"] == ""  # username NEVER populates name!

    assert drow["fields"]["username"] == "only_username_xyz"  # still visible on matched record
    txt_res = dbsearch.search_text("only_username_xyz")
    assert txt_res == []  # searching a username string does not pretend to match names


def test_sqlite_multi_table_and_non_phone_identifiers(isolated_cfg):
    dbp = isolated_cfg.db_dir_path() / "src.sqlite3"
    conn = sqlite3.connect(dbp)
    conn.execute("CREATE TABLE clients (mobile TEXT, name TEXT, national_id TEXT)")
    # National ID looks like a phone but must NEVER be indexed as a phone.
    conn.execute("INSERT INTO clients VALUES (?,?,?)", ("09127770001", "Person One", "09127779999"))
    conn.execute("CREATE TABLE phones_extra (msisdn TEXT, name TEXT)")
    conn.execute("INSERT INTO phones_extra VALUES (?, ?)", ("09123334477", "Backup Person"))
    conn.commit()
    conn.close()

    dbsearch.rebuild(full=True)
    assert dbsearch.search_phone("09127770001")[0]["name"] == "Person One"
    assert dbsearch.search_phone("09127779999") == []  # national_id excluded!
    assert dbsearch.search_phone("09123334477")[0]["name"] == "Backup Person"


def test_sqlite_second_column_exact_query(isolated_cfg):
    dbp = isolated_cfg.db_dir_path() / "src.db"
    conn = sqlite3.connect(dbp)
    conn.execute("CREATE TABLE t (primary_phone TEXT, backup_mobile TEXT, note TEXT)")
    p1 = "09123400071"
    p2 = "09123400072"
    conn.execute("INSERT INTO t VALUES (?, ?, 'x')", (p1, p2))
    conn.commit()
    conn.close()
    dbsearch.rebuild(full=True)
    assert dbsearch.search_phone(p1)
    # Second phone column is indexed into phone2 and searchable too.
    r2 = dbsearch.search_phone(p2)
    assert r2 and r2[0]["phone2"]


def test_incremental_skip_update_delete_and_schema_version(isolated_cfg, monkeypatch):
    d = isolated_cfg.db_dir_path()
    f1 = d / "one.csv"
    f2 = d / "two.csv"
    _write_csv(f1, [["09121111111", "Old Name One"]], header=["phone", "name"])
    _write_csv(f2, [["09122222222", "Keep Name Two"]], header=["phone", "name"])

    s1 = dbsearch.rebuild(full=True)
    assert s1["files_indexed"] == 2 and s1["total_rows"] == 2

    s2 = dbsearch.rebuild(full=False)
    assert s2["files_indexed"] == 0 and s2["files_skipped"] == 2 and s2["rows_indexed"] == 0

    # Update one file and force distinct mtime (no flaky sleep).
    _write_csv(f1, [["09121111111", "New Name One"], ["09124444444", "Added Row"]], header=["phone", "name"])
    st = f1.stat()
    os.utime(f1, (st.st_atime, st.st_mtime + 10))

    s3 = dbsearch.rebuild(full=False)
    assert s3["files_indexed"] == 1 and s3["files_skipped"] == 1
    assert dbsearch.search_text("New Name One")[0]["name"] == "New Name One"
    assert dbsearch.search_text("Old Name One") == []
    assert dbsearch.search_phone("09124444444")
    assert dbsearch.search_phone("09122222222")[0]["name"] == "Keep Name Two"

    f2.unlink()
    s4 = dbsearch.rebuild(full=False)
    assert s4["files_removed"] == 1
    assert dbsearch.search_phone("09122222222") == []

    monkeypatch.setattr(dbsearch, "SCHEMA_VERSION", dbsearch.SCHEMA_VERSION + 1)
    s5 = dbsearch.rebuild(full=False)
    assert s5["rebuilt_full"] is True and s5["total_rows"] == 2
    assert dbsearch.status()["schema_version"] == dbsearch.SCHEMA_VERSION


def test_index_inside_data_dir_is_not_indexed(isolated_cfg):
    d = isolated_cfg.db_dir_path()
    isolated_cfg.db_index = str(d / "localindex.db")
    _write_csv(d / "in.csv", [["09123334445", "A"]], header=["phone", "name"])
    s1 = dbsearch.rebuild(full=True)
    assert s1["files_total"] == 1
    s2 = dbsearch.rebuild(full=False)
    assert s2["files_total"] == 1 and s2["files_skipped"] == 1


def test_xls_rejected_gracefully_and_cp1256_csv_supported(isolated_cfg):
    d = isolated_cfg.db_dir_path()
    (d / "old.xls").write_bytes(b"\xd0\xcf\x11\xe0fake")
    # Legacy Windows-1256 stores Persian Yeh as Arabic Yeh (U+064A); decoder + normalizer handle it.
    with open(d / "fa.csv", "wb") as f:
        f.write("شماره,نام\n09125557777,مريم فارسي\n".encode("cp1256"))
    s = dbsearch.rebuild(full=True)
    assert s["files_total"] == 1  # only fa.csv, not .xls
    assert any(".xls" in e for e in s["errors"])
    assert dbsearch.search_phone("09125557777")
    assert dbsearch.search_text("مریم فارسی")


def test_limits_and_sql_fts_injection_safety(seeded):
    assert len(dbsearch.search_phone(seeded[0]["local"], limit=2)) <= 2
    assert dbsearch.search_phone(seeded[0]["local"], limit=0) == []
    before = dbsearch.status()["total_rows"]
    bad_inputs = [
        '" OR 1=1 --',
        "* OR *",
        '" AND (name:*',
        "x' DROP TABLE records; --",
        "NEAR/0 a b",
        "\\",
        "😀😀",
        "   ",
    ]
    for q in bad_inputs:
        out = dbsearch.search_text(q)
        assert isinstance(out, list) and len(out) <= config.get_config().search_limit
    st = dbsearch.status()
    assert st["ready"] and st["total_rows"] == before
