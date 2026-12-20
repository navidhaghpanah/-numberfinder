"""Generate clearly synthetic sample datasets in 5 formats (CSV, TXT, JSONL, XLSX, SQLite).

All emails use the reserved example.com domain and names contain Sample/Test/نمونه/تست
markers.  These files exist only for local development and offline tests.

Usage:
    python scripts/make_samples.py                 # write examples/sample_data
    python scripts/make_samples.py --seed-data     # also copy into ./data (skip existing)
    python scripts/make_samples.py --out /tmp/s    # custom output directory
"""

from __future__ import annotations

import argparse
import csv
import json
import shutil
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import openpyxl  # noqa: E402
import phonenumbers  # noqa: E402

PERSIAN = str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")


PEOPLE = [
    ("علی", "نمونه", "ali.sample@example.com", "تهران"),
    ("سارا", "آزمون", "sara.test@example.com", "شیراز"),
    ("رضا", "نمونه", "reza.sample@example.com", "اصفهان"),
    ("مریم", "تست", "maryam.test@example.com", "مشهد"),
    ("Hossein", "Sample", "hossein.sample@example.com", "Tehran"),
    ("Alice", "Example", "alice@example.com", "London"),
    ("Graham", "Demo", "graham.demo@example.com", "Tehran"),
    ("نرگس", "نمونه", "narges.test@example.com", "تبریز"),
    ("پارسا", "آزمون", "parsa.test@example.com", "یزد"),
    ("یاسمن", "تست", "yasaman.test@example.com", "رشت"),
    ("Omid", "Example", "omid.example@example.com", "Kerman"),
    ("Shirin", "Sample", "shirin.sample@example.com", "Yazd"),
]


def sample_records() -> list[dict[str, str]]:
    records: list[dict[str, str]] = []
    for i, (first, last, email, city) in enumerate(PEOPLE):
        canonical = f"98912{3456789 + i}"  # e.g. 989123456789 (12 digits, valid IR mobile shape)
        assert len(canonical) == 12 and canonical.startswith("98912")
        local = "0" + canonical[2:]
        plus = "+" + canonical
        idd = "00" + canonical
        assert len(local) == 11 and phonenumbers.is_valid_number(phonenumbers.parse(plus, "IR"))
        records.append(
            {
                "canonical": canonical,
                "local": local,
                "plus": plus,
                "idd": idd,
                "persian": local.translate(PERSIAN),
                "national10": local[1:],  # digits without leading 0
                "first": first,
                "last": last,
                "full_name": f"{first} {last}".strip(),
                "email": email,
                "city": city,
                "username": f"demo_handle_{i + 1:02d}",
                "national_code": f"0012{500000 + i}",  # non-phone 10-digit identifier
            }
        )
    return records


def generate_samples(out_dir: Path) -> list[Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    recs = sample_records()
    written: list[Path] = []

    # 1) CSV with Persian headers.
    csv_path = out_dir / "contacts.csv"
    with open(csv_path, "w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(["شماره همراه", "نام", "ایمیل", "شهر", "توضیح"])
        for i, r in enumerate(recs[:6]):
            phone = r["local"] if i % 2 == 0 else r["plus"]
            w.writerow([phone, r["full_name"], r["email"], r["city"], "داده نمونه آزمایشی"])
    written.append(csv_path)

    # 2) Headerless TXT: one number per line in mixed formats (incl Persian digits & 0098).
    txt_path = out_dir / "phones.txt"
    txt_variants = [
        recs[6]["persian"],
        recs[7]["idd"],
        recs[8]["local"],
        recs[9]["plus"],
        recs[10]["persian"],
        recs[11]["local"],
        recs[0]["idd"],
        recs[1]["plus"],
    ]
    txt_path.write_text("\n".join(txt_variants) + "\n", encoding="utf-8")
    written.append(txt_path)

    # 3) JSONL: first+last split names, Persian keys too, and username != name.
    jsonl_path = out_dir / "users.jsonl"
    lines = []
    for i, r in enumerate(recs):
        if i == 1:
            obj = {
                "نام": r["first"],
                "نام خانوادگی": r["last"],
                "شماره همراه": r["plus"],
                "ایمیل": r["email"],
                "username": r["username"],
            }
        else:
            obj = {
                "first_name": r["first"],
                "last_name": r["last"],
                "mobile": [r["local"], r["idd"], r["persian"]][i % 3],
                "email": r["email"],
                "username": r["username"],
                "role": "test-fixture",
            }
        lines.append(json.dumps(obj, ensure_ascii=False))
    jsonl_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    written.append(jsonl_path)

    # 4) XLSX: mixed string phone formats and numeric cells (leading 0 dropped by Excel).
    xlsx_path = out_dir / "customers.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Contacts"
    ws.append(["mobile", "full_name", "email", "city"])
    for i, r in enumerate(recs[:8]):
        phone_cell = int(r["local"]) if i % 2 == 0 else r["plus"]
        ws.append([phone_cell, r["full_name"], r["email"], r["city"]])
    wb.save(xlsx_path)
    wb.close()
    written.append(xlsx_path)

    # 5) SQLite database with two tables and non-phone national_code column.
    db_path = out_dir / "directory.db"
    if db_path.exists():
        db_path.unlink()
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("PRAGMA journal_mode = DELETE")
        conn.execute(
            "CREATE TABLE people (id INTEGER PRIMARY KEY, tel TEXT, full_name TEXT, "
            "email TEXT, national_code TEXT, note TEXT)"
        )
        for i, r in enumerate(recs):
            conn.execute(
                "INSERT INTO people (tel, full_name, email, national_code, note) VALUES (?, ?, ?, ?, ?)",
                (r["local"], r["full_name"], r["email"], r["national_code"], "رکورد فرضی دموی ربات"),
            )
        conn.execute("CREATE TABLE extra_contacts (msisdn TEXT, label TEXT)")
        for i in range(3):
            r = recs[(i + 5) % len(recs)]
            conn.execute(
                "INSERT INTO extra_contacts (msisdn, label) VALUES (?, ?)",
                (r["persian"], "جدول دوم برای تست"),
            )
        conn.commit()
    finally:
        conn.close()
    written.append(db_path)
    return written


def main() -> None:
    parser = argparse.ArgumentParser(description="ساخت دیتاست‌های نمونهٔ فرضی در ۵ فرمت")
    parser.add_argument("--out", default=str(ROOT / "examples" / "sample_data"))
    parser.add_argument("--seed-data", action="store_true", help="کپی در پوشه data/")
    parser.add_argument("--force", action="store_true", help="بازنویسی فایل‌های هم‌نام در data/")
    args = parser.parse_args()

    out_dir = Path(args.out).resolve()
    paths = generate_samples(out_dir)
    print(f"✅ {len(paths)} فایل نمونهٔ کاملاً فرضی ساخته شد در {out_dir}:")
    for p in paths:
        print(f"   • {p.name} ({p.stat().st_size:,} بایت)")

    if args.seed_data:
        data_dir = ROOT / "data"
        data_dir.mkdir(parents=True, exist_ok=True)
        copied = 0
        for src in paths:
            dst = data_dir / src.name
            if dst.exists() and not args.force:
                print(f"   ↪ رد شد (از قبل وجود دارد): {dst.name}")
                continue
            shutil.copy2(src, dst)
            copied += 1
        print(f"✅ {copied} فایل نمونه به پوشه data کپی شد (داده‌های شخصی بازنویسی نشدند).")


if __name__ == "__main__":
    main()
