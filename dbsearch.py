"""Incremental full-text and phone indexing over user-owned local datasets.

Supported inputs inside ``DB_DIR``: CSV, TSV, TXT, JSONL (and NDJSON), XLSX and
SQLite databases (.db/.sqlite/.sqlite3), with or without header rows.

A single SQLite database (``DB_INDEX``) holds the indexed ``records`` table,
metadata, ``files`` tracking table (mtime + size) and an external-content FTS5
index kept in sync by triggers.
"""

from __future__ import annotations

import csv
import itertools
import json
import os
import re
import sqlite3
import threading
import time
import unicodedata
from datetime import date, datetime
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator

import openpyxl

import config
from phoneinfo import normalize_phone, looks_like_phone, to_english_digits

SCHEMA_VERSION = 2
SUPPORTED_EXTENSIONS = {
    ".csv",
    ".tsv",
    ".txt",
    ".jsonl",
    ".ndjson",
    ".xlsx",
    ".db",
    ".sqlite",
    ".sqlite3",
}
SQLITE_EXTENSIONS = {".db", ".sqlite", ".sqlite3"}
TEXT_EXTENSIONS = {".csv", ".tsv", ".txt"}

SAMPLE_ROWS = 200
BATCH_SIZE = 2000
MAX_CELL_CHARS = 2000
MAX_BODY_CHARS = 24000

ProgressCallback = Callable[[str], None]

_REBUILD_LOCK = threading.RLock()
_READY_CACHE: set[tuple[str, str]] = set()

# Column roles: phone, email, name, first_name, last_name, username, other.
_USERNAME_PHRASES = {
    "username",
    "user name",
    "login",
    "login name",
    "user login",
    "handle",
    "user handle",
    "twitter",
    "instagram",
    "telegram username",
    "tg username",
    "نام کاربری",
    "یوزرنیم",
    "یوزر",
    "آیدی",
    "ایدی",
}
_FULL_NAME_PHRASES = {
    "name",
    "full name",
    "fullname",
    "display name",
    "contact name",
    "person name",
    "نام کامل",
    "نام و نام خانوادگی",
    "نام و نامخانوادگی",
    "اسم",
    "اسم کامل",
}
_FIRST_NAME_PHRASES = {
    "first name",
    "firstname",
    "fname",
    "given name",
    "givenname",
    "نام",
}
_LAST_NAME_PHRASES = {
    "last name",
    "lastname",
    "surname",
    "family name",
    "familyname",
    "family",
    "lname",
    "نام خانوادگی",
    "نام خانواده",
    "نامخانوادگی",
    "خانوادگی",
    "فامیل",
}
_PHONE_PHRASES = {
    "phone",
    "phone number",
    "phonenumber",
    "mobile",
    "mobile number",
    "mobilenumber",
    "mobile no",
    "tel",
    "telephone",
    "telephone number",
    "cell",
    "cell phone",
    "cellphone",
    "msisdn",
    "contact number",
    "contact phone",
    "contact no",
    "whatsapp",
    "whatsapp number",
    "شماره",
    "تلفن",
    "شماره تلفن",
    "شماره تماس",
    "تلفن تماس",
    "همراه",
    "موبایل",
    "موبايل",
    "شماره همراه",
    "شماره موبایل",
    "شماره موبايل",
    "تلفن همراه",
}
_EMAIL_PHRASES = {
    "email",
    "email address",
    "emailaddress",
    "mail",
    "e mail",
    "mail address",
    "ایمیل",
    "ایمیل آدرس",
    "پست الکترونیک",
    "پست الکترونیکی",
}
# Known headers that are not personal names (also helps header detection).
_KNOWN_OTHER_PHRASES = {
    "id",
    "row id",
    "code",
    "city",
    "country",
    "province",
    "state",
    "address",
    "date",
    "created at",
    "updated at",
    "status",
    "note",
    "notes",
    "description",
    "comment",
    "job",
    "title",
    "postal code",
    "postalcode",
    "zip",
    "zipcode",
    "zip code",
    "national code",
    "nationalcode",
    "national id",
    "nationalid",
    "national number",
    "id card",
    "identity number",
    "ssn",
    "iban",
    "card number",
    "account number",
    "کد",
    "شناسه",
    "شهر",
    "استان",
    "کشور",
    "آدرس",
    "تاریخ",
    "وضعیت",
    "یادداشت",
    "توضیحات",
    "شغل",
    "سمت",
    "کد پستی",
    "کدپستی",
    "شماره ملی",
    "کد ملی",
    "کدملی",
    "شناسه ملی",
    "شماره حساب",
    "شماره کارت",
    "شماره شبا",
}

_NON_PHONE_CONTEXT_TOKENS = {
    "ملی",
    "پستی",
    "حساب",
    "بانکی",
    "بانک",
    "کارت",
    "شبا",
    "کد",
}
_PHONE_TOKENS = {
    "phone",
    "mobile",
    "tel",
    "telephone",
    "msisdn",
    "cellphone",
}
_PERSIAN_PHONE_TOKENS = {"همراه", "موبایل", "موبايل", "تلفن"}
_EMAIL_TOKENS = {"email", "mail"}
_FA_TOKEN_RE = re.compile(r"[a-z]+|[\u0600-\u06ff]+")

_EMAIL_SEARCH_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
_PHONE_SEARCH_RE = re.compile(r"(?<!\d)\+?\d[\d\s().\-]{8,24}\d(?!\d)")
_FTS_TOKEN_RE = re.compile(r"[^\W_]+", flags=re.UNICODE)
_ARABIC_DIACRITICS_RE = re.compile(r"[\u064b-\u065f\u0670\u0640]")
_SPACES_RE = re.compile(r"[\s\u200c]+", flags=re.UNICODE)

MATCH_LABELS = {
    "phone_exact": "تطابق دقیق شماره",
    "phone_tail": "تطابق تقریبی (۹ رقم آخر)",
    "email_exact": "تطابق دقیق ایمیل",
    "name_exact": "تطابق دقیق نام",
    "name_prefix": "تطابق ابتدای نام",
    "fts": "تطابق متنی",
    "contains": "تطابق بخشی از متن",
}


# ---------------------------------------------------------------------------
# Normalization helpers
# ---------------------------------------------------------------------------

def normalize_text(value: object) -> str:
    """Casefold, normalize Persian/Arabic variants and collapse spaces/ZWNJ."""
    s = to_english_digits("" if value is None else value)
    s = s.replace("\u064a", "ی").replace("\u0643", "ک").replace("\u0649", "ی")
    s = _ARABIC_DIACRITICS_RE.sub("", s)
    s = unicodedata.normalize("NFC", s)
    s = _SPACES_RE.sub(" ", s).strip().casefold()
    return s


def normalize_email(value: object) -> str:
    s = to_english_digits("" if value is None else value).strip().casefold()
    m = _EMAIL_SEARCH_RE.search(s)
    if m:
        return m.group(0)
    return s.strip("<> \t\r\n")


def _header_norm(raw: object) -> tuple[str, list[str]]:
    text = "" if raw is None else str(raw).strip()
    # Split camelCase (PhoneNumber -> Phone Number) and separators.
    text = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", text)
    text = re.sub(r"(?<=[A-Z])(?=[A-Z][a-z])", " ", text)
    norm = normalize_text(text).replace("_", " ")
    norm = re.sub(r"[-./\\|:؛،]+", " ", norm)
    norm = re.sub(r"\s+", " ", norm).strip()
    tokens = _FA_TOKEN_RE.findall(norm)
    return norm, tokens


def _header_role(raw_header: object) -> str | None:
    compact, tokens = _header_norm(raw_header)
    if not compact:
        return None
    token_set = set(tokens)

    # Username must be decided before name (token-aware, not substring 'name').
    if (
        compact in _USERNAME_PHRASES
        or "username" in token_set
        or "نام کاربری" in compact
        or "یوزرنیم" in token_set
        or ("نام" in token_set and "کاربری" in token_set)
        or ("user" in token_set and "name" in token_set and compact in {"user name"})
    ):
        return "username"

    if compact in _EMAIL_PHRASES or token_set & _EMAIL_TOKENS:
        return "email"

    # Explicit non-phone numeric identifiers (national ID, postal code, IBAN...).
    explicit_phone = bool(token_set & {"phone", "mobile", "tel", "telephone"}) or bool(
        token_set & _PERSIAN_PHONE_TOKENS
    )
    if compact in _KNOWN_OTHER_PHRASES or (
        token_set & _NON_PHONE_CONTEXT_TOKENS and not explicit_phone
    ):
        return "no_phone"

    if (
        compact in _PHONE_PHRASES
        or token_set & _PHONE_TOKENS
        or token_set & _PERSIAN_PHONE_TOKENS
    ):
        return "phone"

    if compact in _LAST_NAME_PHRASES or token_set & {"lastname", "surname", "lname"}:
        return "last_name"
    if "خانوادگی" in token_set:
        return "last_name"

    if compact in _FIRST_NAME_PHRASES or token_set & {"firstname", "fname"}:
        return "first_name"
    if compact in {"given", "first"} and not (token_set - {"given", "first"}):
        return "first_name"

    if compact in _FULL_NAME_PHRASES or "name" in token_set or "اسم" in token_set:
        return "name"

    return None


def _stringify(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        s = "بله" if value else "خیر"
    elif isinstance(value, float):
        s = str(int(value)) if value.is_integer() else str(value)
    elif isinstance(value, datetime):
        s = value.isoformat(sep=" ")
    elif isinstance(value, date):
        s = value.isoformat()
    elif isinstance(value, bytes):
        s = value.decode("utf-8", errors="replace")
    elif isinstance(value, (dict, list)):
        s = json.dumps(value, ensure_ascii=False)
    else:
        s = str(value)
    if "\x00" in s:
        s = s.replace("\x00", " ")
    s = s.strip()
    if len(s) > MAX_CELL_CHARS:
        s = s[:MAX_CELL_CHARS]
    return s


def _cell_has_value(value: Any) -> bool:
    return value is not None and _stringify(value) != ""


def _row_has_value(cells: Iterable[Any]) -> bool:
    return any(_cell_has_value(c) for c in cells)


def _looks_like_email_value(value: Any) -> bool:
    s = "" if value is None else str(value).strip()
    return "@" in s and bool(_EMAIL_SEARCH_RE.search(s))


def _looks_like_phone_value(value: Any) -> bool:
    s = to_english_digits("" if value is None else value).strip()
    if not s or "@" in s:
        return False
    canon = normalize_phone(s)
    if not canon:
        return False
    digits = "".join(ch for ch in s if ch.isdigit())
    return (
        s.startswith(("+", "00", "0"))
        or digits.startswith("98") and len(digits) >= 11
        or len(digits) in (10, 11, 12, 13, 14, 15)
    )


def _sample_phone_ratio(values: list[str]) -> float:
    if not values:
        return 0.0
    return sum(1 for v in values if _looks_like_phone_value(v)) / len(values)


def _sample_email_ratio(values: list[str]) -> float:
    if not values:
        return 0.0
    return sum(1 for v in values if _looks_like_email_value(v)) / len(values)


def _sample_name_ratio(values: list[str]) -> float:
    if not values:
        return 0.0
    hits = 0
    for v in values:
        s = v.strip()
        has_letter = any(ch.isalpha() for ch in s)
        digit_count = sum(ch.isdigit() for ch in s)
        if has_letter and digit_count <= 2 and len(s) <= 100 and "\n" not in s:
            hits += 1
    return hits / len(values)


def _looks_like_header(first_row: list[Any], later_rows: list[list[Any]]) -> bool:
    # Known header label in row 1 (phone/name/email/username/known metadata).
    if any(_header_role(_stringify(c)) is not None for c in first_row if _cell_has_value(c)):
        return True
    if len(first_row) <= 1:
        return False
    # Otherwise: only call row 1 a header when data-like phone/email values start in row 2+.
    first_has_phone_or_email = any(
        _looks_like_phone_value(c) or _looks_like_email_value(c) for c in first_row
    )
    if first_has_phone_or_email:
        return False
    for r in later_rows[:5]:
        if any(_looks_like_phone_value(c) or _looks_like_email_value(c) for c in r):
            return True
    return False


def _clean_headers(first_row: list[Any]) -> tuple[list[str], list[bool]]:
    ncols = max(1, len(first_row))
    seen: dict[str, int] = {}
    headers: list[str] = []
    auto_mask: list[bool] = []
    for i in range(ncols):
        raw = _stringify(first_row[i]) if i < len(first_row) else ""
        auto = not raw.strip()
        base = (raw.strip()[:120] if raw.strip() else f"column_{i + 1}")
        count = seen.get(base, 0) + 1
        seen[base] = count
        headers.append(base if count == 1 else f"{base}_{count}")
        auto_mask.append(auto)
    return headers, auto_mask


def _column_values(rows: list[list[Any]], col: int) -> list[str]:
    out: list[str] = []
    for r in rows:
        if col < len(r):
            s = _stringify(r[col])
            if s:
                out.append(s)
    return out


def _roles_for_columns(
    headers: list[str],
    sample_rows: list[list[Any]],
    auto_mask: list[bool],
) -> list[str]:
    roles: list[str] = []
    inferred_name_used = any(
        _header_role(h) in ("name", "first_name", "last_name") for h in headers
    )
    for i, h in enumerate(headers):
        explicit = _header_role(h)
        role = explicit or "other"
        if role == "other":
            samples = _column_values(sample_rows, i)
            if _sample_phone_ratio(samples) >= 0.6:
                role = "phone"
            elif _sample_email_ratio(samples) >= 0.5:
                role = "email"
            elif (
                (auto_mask[i] if i < len(auto_mask) else False)
                and not inferred_name_used
                and _sample_name_ratio(samples) >= 0.5
            ):
                role = "name"
                inferred_name_used = True
        roles.append(role)
    return roles


_INSERT_SQL = (
    "INSERT INTO records "
    "(file, row_num, source_table, data_json, phone, phone2, phone_tail, name, name_norm, email, body_norm) "
    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
)


def _make_insert_tuple(
    file_rel: str,
    row_num: int,
    source_table: str,
    fields: dict[str, str],
    roles_map: dict[str, str],
) -> tuple:
    phones: list[str] = []
    email = ""
    full_name = ""
    first_name = ""
    last_name = ""
    body_vals: list[str] = []

    for col, val in fields.items():
        role = roles_map.get(col, "other")
        if role == "phone":
            canon = normalize_phone(val)
            if canon and canon not in phones and len(phones) < 2:
                phones.append(canon)
        elif role == "email":
            if not email:
                em = normalize_email(val)
                if "@" in em:
                    email = em
        elif role == "name":
            if not full_name:
                full_name = val
        elif role == "first_name":
            if not first_name:
                first_name = val
        elif role == "last_name":
            if not last_name:
                last_name = val
        elif role == "username":
            # Username is preserved in fields for display, but is neither name nor
            # matched as a name/email query (handoff rule: username != name).
            pass
        else:
            body_vals.append(val)

    # Phone values in unexpected columns or free-text lines (.txt, notes...),
    # skipping explicitly non-phone numeric columns (national ID, postal code...).
    if not phones:
        for col, val in itertools.islice(fields.items(), 30):
            if roles_map.get(col) == "no_phone":
                continue
            if any(ch.isdigit() for ch in to_english_digits(val)):
                candidates = [normalize_phone(val)] if _looks_like_phone_value(val) else []
                if not candidates:
                    eng = to_english_digits(val)
                    candidates = [
                        normalize_phone(m.group(0))
                        for m in _PHONE_SEARCH_RE.finditer(eng)
                    ]
                for canon in candidates:
                    if canon and canon not in phones and len(phones) < 2:
                        phones.append(canon)
                if phones:
                    break

    # Emails placed under non-standard headers.
    if not email:
        for val in itertools.islice(fields.values(), 40):
            if "@" in val:
                m = _EMAIL_SEARCH_RE.search(val)
                if m:
                    email = m.group(0).casefold()
                    break

    if full_name:
        name = full_name
    elif first_name or last_name:
        name = f"{first_name} {last_name}".strip()
    else:
        name = ""

    # If a single text column was classified first_name only, still show it as name.
    name = name[:300]
    phone = phones[0] if phones else ""
    phone2 = phones[1] if len(phones) > 1 else ""
    phone_tail = phone[-9:] if len(phone) >= 9 else ""
    name_norm = normalize_text(name)
    body_norm = normalize_text(" ".join(body_vals))[:MAX_BODY_CHARS]
    data_json = json.dumps(fields, ensure_ascii=False, separators=(",", ":"))

    return (
        file_rel,
        int(row_num),
        source_table or "",
        data_json,
        phone,
        phone2,
        phone_tail,
        name,
        name_norm,
        email,
        body_norm,
    )


# ---------------------------------------------------------------------------
# Source readers
# ---------------------------------------------------------------------------

def _detect_encoding(path: Path) -> str:
    with open(path, "rb") as f:
        raw = f.read(65536)
    if raw.startswith(b"\xef\xbb\xbf"):
        return "utf-8-sig"
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return "utf-16"
    try:
        raw.decode("utf-8")
        return "utf-8"
    except UnicodeDecodeError:
        try:
            raw.decode("cp1256")
            return "cp1256"
        except UnicodeDecodeError:
            return "latin-1"


def _choose_delimiter(path: Path, encoding: str) -> str | None:
    ext = path.suffix.lower()
    order = ["\t", ",", ";", "|"] if ext == ".tsv" else [",", ";", "\t", "|"]
    try:
        with open(path, "r", encoding=encoding, errors="replace", newline="") as f:
            lines = []
            for _ in range(40):
                line = f.readline()
                if not line:
                    break
                if line.strip():
                    lines.append(line.rstrip("\r\n"))
    except OSError:
        lines = []
    if not lines:
        return None if ext == ".txt" else "\t" if ext == ".tsv" else ","
    best = max(order, key=lambda d: sum(line.count(d) for line in lines) / len(lines))
    avg = sum(line.count(best) for line in lines) / len(lines)
    if avg < 0.5:
        return None if ext == ".txt" else ("\t" if ext == ".tsv" else ",")
    return best


def _raw_delimited_rows(path: Path) -> Iterator[tuple[int, list[Any]]]:
    try:
        csv.field_size_limit(16 * 1024 * 1024)
    except OverflowError:
        pass
    encoding = _detect_encoding(path)
    delim = _choose_delimiter(path, encoding)
    with open(path, "r", encoding=encoding, errors="replace", newline="") as f:
        if delim is None:
            for i, line in enumerate(f, 1):
                val = line.strip()
                if val:
                    yield i, [val]
        else:
            reader = csv.reader(f, delimiter=delim, quotechar='"')
            for i, cells in enumerate(reader, 1):
                if _row_has_value(cells):
                    yield i, list(cells)


def _iter_tabular_source(
    path: Path,
    file_rel: str,
    source_table: str,
    raw_rows: Iterator[tuple[int, list[Any]]],
) -> Iterator[tuple]:
    """Buffer only first SAMPLE_ROWS non-empty rows, then stream everything."""
    it = iter(raw_rows)
    try:
        buf: list[tuple[int, list[Any]]] = []
        for item in it:
            buf.append(item)
            if len(buf) >= SAMPLE_ROWS:
                break

        if not buf:
            return

        first_row_num, first_cells = buf[0]
        has_header = _looks_like_header(first_cells, [r[1] for r in buf[1:]])

        if has_header:
            headers, auto_mask = _clean_headers(first_cells)
            sample_data = [cells for _, cells in buf[1:]]
            data_iter = itertools.chain((x for x in buf[1:]), it)
        else:
            ncols = max(1, max(len(c) for _, c in buf))
            headers = [f"column_{i + 1}" for i in range(ncols)]
            auto_mask = [True] * ncols
            sample_data = [cells for _, cells in buf]
            data_iter = itertools.chain(buf, it)

        roles = _roles_for_columns(headers, sample_data, auto_mask)
        roles_map = dict(zip(headers, roles))

        for row_num, cells in data_iter:
            if not _row_has_value(cells):
                continue
            fields: dict[str, str] = {}
            limit_cols = len(headers)
            for i in range(min(len(cells), limit_cols)):
                val = _stringify(cells[i])
                if val:
                    fields[headers[i]] = val
            # If ragged row is wider than detected columns, preserve extra cells in text.
            extra_cells = [
                _stringify(c) for c in cells[limit_cols:] if _stringify(c)
            ]
            if extra_cells:
                fields["extra"] = " ".join(extra_cells)[:MAX_CELL_CHARS]
            if fields:
                yield _make_insert_tuple(
                    file_rel, row_num, source_table, fields, roles_map
                )
    finally:
        close = getattr(it, "close", None)
        if callable(close):
            close()


def _iter_text_file(path: Path, file_rel: str) -> Iterator[tuple]:
    label = path.name
    return _iter_tabular_source(path, file_rel, label, _raw_delimited_rows(path))


def _iter_jsonl_file(path: Path, file_rel: str) -> Iterator[tuple]:
    enc = _detect_encoding(path)
    with open(path, "r", encoding=enc, errors="replace") as f:
        valid: list[tuple[int, dict[str, Any]]] = []
        for line_no, line in enumerate(f, 1):
            s = line.strip()
            if not s:
                continue
            try:
                obj = json.loads(s)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict):
                valid.append((line_no, obj))
            elif isinstance(obj, list):
                valid.append((line_no, {f"column_{i + 1}": v for i, v in enumerate(obj)}))
            if len(valid) >= SAMPLE_ROWS:
                break

        # Remaining generator for the rest of the file.
        rest_line_start = valid[-1][0] if valid else 0

        def _rest():
            # If file had fewer than SAMPLE_ROWS valid rows, 'f' is already at EOF.
            # Otherwise continue from current position, skipping already-counted physical lines.
            current_seen = rest_line_start
            for line_no, line in enumerate(f, current_seen + 1):
                s = line.strip()
                if not s:
                    continue
                try:
                    obj = json.loads(s)
                except json.JSONDecodeError:
                    continue
                if isinstance(obj, dict):
                    yield line_no, obj
                elif isinstance(obj, list):
                    yield line_no, {
                        f"column_{i + 1}": v for i, v in enumerate(obj)
                    }

        # Build the same column-role machinery using positional keys from the union
        # of sample keys, and handle extra late keys per row.
        keys: list[str] = []
        for _, obj in valid:
            for k in obj.keys():
                ks = str(k)[:120]
                if ks not in keys:
                    keys.append(ks)
        if not keys and not valid:
            return

        def _to_cells(d: dict[str, Any]) -> list[Any]:
            return [d.get(k, "") for k in keys]

        # Sample dicts aligned with `keys`.  Only positional list keys (column_N)
        # get value-inferred name roles; named keys like "city"/"bio" stay in body.
        sample_lists = [_to_cells(obj) for _, obj in valid]
        auto_mask = [bool(re.fullmatch(r"column_\d+", k)) for k in keys]
        roles = _roles_for_columns(keys, sample_lists, auto_mask)
        roles_map = dict(zip(keys, roles))
        all_rows = itertools.chain(valid, _rest())

        try:
            for row_num, obj in all_rows:
                fields: dict[str, str] = {}
                row_roles = dict(roles_map)
                for col in keys:
                    val = _stringify(obj.get(col, ""))
                    if val:
                        fields[col] = val
                # Extra keys not present in the sample get sensible column roles too.
                for raw_k, raw_v in obj.items():
                    col = str(raw_k)[:120]
                    if col in roles_map:
                        continue
                    val = _stringify(raw_v)
                    if not val:
                        continue
                    role = _header_role(col)
                    if not role:
                        if _looks_like_phone_value(val):
                            role = "phone"
                        elif _looks_like_email_value(val):
                            role = "email"
                        else:
                            role = "other"
                    fields[col] = val
                    row_roles[col] = role
                if fields:
                    yield _make_insert_tuple(
                        file_rel, row_num, path.name, fields, row_roles
                    )
        finally:
            # File closed by context manager on generator close.
            pass


def _iter_xlsx_file(path: Path, file_rel: str) -> Iterator[tuple]:
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    try:
        for sheet_name in wb.sheetnames:
            ws = wb[sheet_name]
            raw = (
                (idx, list(row))
                for idx, row in enumerate(ws.iter_rows(values_only=True), 1)
                if _row_has_value(row)
            )
            label = path.name if len(wb.sheetnames) == 1 else f"{path.name} › {sheet_name}"
            yield from _iter_tabular_source(path, file_rel, label, raw)
    finally:
        wb.close()


def _quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _iter_sqlite_file(path: Path, file_rel: str) -> Iterator[tuple]:
    uri = path.resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=15.0)
    try:
        conn.execute("PRAGMA query_only = ON")
        rows = conn.execute(
            "SELECT name, sql FROM sqlite_master "
            "WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        ).fetchall()
        virtual_names = [
            name for name, sql in rows
            if sql and sql.lstrip().lower().startswith("create virtual table")
        ]
        for name, sql in rows:
            is_virtual = name in virtual_names
            # Skip shadow tables belonging to virtual (FTS/RTREE...) tables.
            if not is_virtual and any(
                name != v and name.startswith(v + "_") for v in virtual_names
            ):
                continue
            cur = conn.execute(f"SELECT * FROM {_quote_ident(name)}")
            cols = [str(d[0]) for d in (cur.description or [])]
            headers, auto_mask = _clean_headers(cols)
            try:
                sample_batches: list[list[Any]] = []
                exhausted = False
                # Peek first SAMPLE_ROWS rows from cursor.
                while len(sample_batches) < SAMPLE_ROWS:
                    chunk = cur.fetchmany(min(500, SAMPLE_ROWS - len(sample_batches)))
                    if not chunk:
                        exhausted = True
                        break
                    for r in chunk:
                        sample_batches.append(list(r))
                        if len(sample_batches) >= SAMPLE_ROWS:
                            break
                roles = _roles_for_columns(headers, sample_batches, auto_mask)

                def _tuples():
                    nonlocal exhausted
                    for r in sample_batches:
                        yield list(r)
                    while not exhausted:
                        chunk = cur.fetchmany(BATCH_SIZE)
                        if not chunk:
                            exhausted = True
                            break
                        for r in chunk:
                            yield list(r)

                roles_map = dict(zip(headers, roles))
                # Apply same header logic as CSV if a header row was inside table? No:
                # SQL columns ARE headers, so rows are always data rows.  Value-infer roles
                # above on positional values; process rows directly.
                idx_counter = 0
                table_label = f"{path.name} › {name}"
                for values in _tuples():
                    idx_counter += 1
                    fields: dict[str, str] = {}
                    for i in range(min(len(values), len(headers))):
                        val = _stringify(values[i])
                        if val:
                            fields[headers[i]] = val
                    if fields:
                        yield _make_insert_tuple(
                            file_rel, idx_counter, table_label, fields, roles_map
                        )
            finally:
                cur.close()
    finally:
        conn.close()


def _iter_source_file(path: Path, file_rel: str) -> Iterator[tuple]:
    ext = path.suffix.lower()
    if ext in TEXT_EXTENSIONS:
        return _iter_text_file(path, file_rel)
    if ext in {".jsonl", ".ndjson"}:
        return _iter_jsonl_file(path, file_rel)
    if ext == ".xlsx":
        return _iter_xlsx_file(path, file_rel)
    if ext in SQLITE_EXTENSIONS:
        return _iter_sqlite_file(path, file_rel)
    raise ValueError(f"فرمت فایل پشتیبانی نمی‌شود: {ext}")


# ---------------------------------------------------------------------------
# Index schema and lifecycle
# ---------------------------------------------------------------------------

_DDL = (
    """
    CREATE TABLE meta (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE files (
        path TEXT PRIMARY KEY,
        mtime REAL NOT NULL,
        size INTEGER NOT NULL,
        rows INTEGER NOT NULL DEFAULT 0,
        indexed_at REAL NOT NULL
    )
    """,
    """
    CREATE TABLE records (
        id INTEGER PRIMARY KEY,
        file TEXT NOT NULL,
        row_num INTEGER NOT NULL,
        source_table TEXT NOT NULL DEFAULT '',
        data_json TEXT NOT NULL,
        phone TEXT NOT NULL DEFAULT '',
        phone2 TEXT NOT NULL DEFAULT '',
        phone_tail TEXT NOT NULL DEFAULT '',
        name TEXT NOT NULL DEFAULT '',
        name_norm TEXT NOT NULL DEFAULT '',
        email TEXT NOT NULL DEFAULT '',
        body_norm TEXT NOT NULL DEFAULT ''
    )
    """,
    "CREATE INDEX idx_records_file ON records(file)",
    "CREATE INDEX idx_records_phone ON records(phone)",
    "CREATE INDEX idx_records_phone2 ON records(phone2)",
    "CREATE INDEX idx_records_phone_tail ON records(phone_tail)",
    "CREATE INDEX idx_records_name_norm ON records(name_norm)",
    "CREATE INDEX idx_records_email ON records(email)",
    """
    CREATE VIRTUAL TABLE records_fts USING fts5(
        name_norm, email, body_norm,
        content='records', content_rowid='id',
        tokenize='unicode61 remove_diacritics 2'
    )
    """,
    """
    CREATE TRIGGER records_ai AFTER INSERT ON records BEGIN
        INSERT INTO records_fts(rowid, name_norm, email, body_norm)
        VALUES (new.id, new.name_norm, new.email, new.body_norm);
    END
    """,
    """
    CREATE TRIGGER records_ad AFTER DELETE ON records BEGIN
        INSERT INTO records_fts(records_fts, rowid, name_norm, email, body_norm)
        VALUES ('delete', old.id, old.name_norm, old.email, old.body_norm);
    END
    """,
)


def _open_rw(index_path: Path) -> sqlite3.Connection:
    index_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(index_path), timeout=60.0, isolation_level=None)
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 60000")
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute("PRAGMA temp_store = MEMORY")
    conn.execute("PRAGMA cache_size = -65536")
    return conn


def _open_ro(index_path: Path) -> sqlite3.Connection:
    uri = index_path.resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=30.0)
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


def _create_schema(conn: sqlite3.Connection) -> None:
    for stmt in _DDL:
        conn.execute(stmt)
    conn.execute(
        "INSERT OR REPLACE INTO meta(key, value) VALUES ('schema_version', ?)",
        (str(SCHEMA_VERSION),),
    )


def _drop_schema(conn: sqlite3.Connection) -> None:
    for stmt in (
        "DROP TRIGGER IF EXISTS records_ai",
        "DROP TRIGGER IF EXISTS records_ad",
        "DROP TABLE IF EXISTS records_fts",
        "DROP TABLE IF EXISTS records",
        "DROP TABLE IF EXISTS files",
        "DROP TABLE IF EXISTS meta",
    ):
        conn.execute(stmt)


def _read_schema_version(index_path: Path) -> str | None:
    if not index_path.exists():
        return None
    try:
        conn = _open_ro(index_path)
        try:
            row = conn.execute(
                "SELECT value FROM meta WHERE key = 'schema_version'"
            ).fetchone()
            return str(row[0]) if row and row[0] is not None else None
        finally:
            conn.close()
    except sqlite3.Error:
        return None


def _schema_matches(index_path: Path) -> bool:
    if not index_path.exists():
        return False
    key = (str(index_path.resolve()), str(SCHEMA_VERSION))
    if key in _READY_CACHE:
        return True
    ok = _read_schema_version(index_path) == str(SCHEMA_VERSION)
    if ok:
        _READY_CACHE.add(key)
    return ok


def _scan_sources() -> dict[str, Path]:
    cfg = config.get_config()
    data_dir = cfg.db_dir_path().resolve()
    data_dir.mkdir(parents=True, exist_ok=True)
    excluded_paths = {
        cfg.db_index_path().resolve(),
        cfg.bot_db_path().resolve(),
    }
    excluded_exact = set(excluded_paths)
    for p in list(excluded_paths):
        for suffix in ("-wal", "-shm", "-journal"):
            excluded_exact.add(Path(f"{p}{suffix}"))

    found: dict[str, Path] = {}
    for root, dirs, files in os.walk(data_dir):
        # Ignore hidden directories (also avoids .git etc.).
        dirs[:] = sorted(d for d in dirs if not d.startswith("."))
        root_path = Path(root)
        for name in sorted(files):
            if name.startswith(".") or name.endswith(".part"):
                continue
            fp = root_path / name
            if fp.suffix.lower() not in SUPPORTED_EXTENSIONS:
                continue
            try:
                resolved = fp.resolve()
            except OSError:
                continue
            if resolved in excluded_exact:
                continue
            rel = fp.relative_to(data_dir).as_posix()
            found[rel] = fp
    return dict(sorted(found.items()))


def _progress(cb: ProgressCallback | None, msg: str) -> None:
    if cb is None:
        return
    try:
        cb(msg)
    except Exception:
        # Progress reporting must never abort indexing.
        pass


def rebuild(
    full: bool = False,
    progress: ProgressCallback | None = None,
    **kwargs,
) -> dict:
    """Build or update ``DB_INDEX`` incrementally from files in ``DB_DIR``.

    - Unchanged files (mtime + size) are skipped.
    - Changed files replace only their own rows.
    - Deleted source files have their rows removed.
    - Missing or schema-mismatched indexes trigger a clean full rebuild.
    """
    if "on_progress" in kwargs and progress is None:
        progress = kwargs["on_progress"]

    start = time.monotonic()
    cfg = config.get_config()
    index_path = cfg.db_index_path()
    data_dir = cfg.db_dir_path().resolve()
    index_path.parent.mkdir(parents=True, exist_ok=True)
    data_dir.mkdir(parents=True, exist_ok=True)

    with _REBUILD_LOCK:
        schema_version_now = _read_schema_version(index_path)
        was_full = bool(full or schema_version_now != str(SCHEMA_VERSION))
        _progress(progress, "شروع بازسازی کامل ایندکس…" if was_full else "بررسی تغییرات فایل‌ها…")

        sources = _scan_sources()
        disk_stats: dict[str, tuple[float, int]] = {}
        missing_during_scan: list[str] = []
        for rel, p in sources.items():
            try:
                st = p.stat()
                disk_stats[rel] = (float(st.st_mtime), int(st.st_size))
            except OSError:
                missing_during_scan.append(rel)

        xls_count = 0
        for root, _, files in os.walk(data_dir):
            for name in files:
                if not name.startswith(".") and name.lower().endswith(".xls"):
                    xls_count += 1

        errors: list[str] = []
        files_indexed = 0
        files_skipped = 0
        files_removed = 0
        rows_indexed = 0
        total_files = len(sources)

        conn = _open_rw(index_path)
        try:
            conn.execute("PRAGMA synchronous = OFF")
            if was_full:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    _drop_schema(conn)
                    _create_schema(conn)
                    conn.execute(
                        "INSERT OR REPLACE INTO meta(key, value) VALUES ('last_full_build', ?)",
                        (str(time.time()),),
                    )
                    conn.commit()
                except Exception:
                    conn.rollback()
                    raise
            else:
                # Ensure required tables exist even if an empty file was created externally.
                row = conn.execute("SELECT name FROM sqlite_master WHERE name='files'").fetchone()
                if row is None:
                    was_full = True
                    conn.execute("BEGIN IMMEDIATE")
                    _drop_schema(conn)
                    _create_schema(conn)
                    conn.commit()

            # Remove rows belonging to deleted source files.
            deleted_rels = set()
            try:
                known_files = {
                    r[0]: (float(r[1]), int(r[2]))
                    for r in conn.execute("SELECT path, mtime, size FROM files").fetchall()
                }
                orphan_candidates = {
                    r[0] for r in conn.execute("SELECT DISTINCT file FROM records").fetchall()
                }
            except sqlite3.Error:
                known_files = {}
                orphan_candidates = set()

            for rel in sorted((set(known_files) - set(sources)) | (orphan_candidates - set(sources))):
                if rel not in known_files and rel not in orphan_candidates:
                    continue
                conn.execute("BEGIN IMMEDIATE")
                try:
                    conn.execute("DELETE FROM records WHERE file = ?", (rel,))
                    conn.execute("DELETE FROM files WHERE path = ?", (rel,))
                    conn.commit()
                    deleted_rels.add(rel)
                    if rel in known_files:
                        files_removed += 1
                except Exception:
                    conn.rollback()
                    raise

            # Drop stale orphan rows whose source still exists but no files row committed.
            stray = orphan_candidates - set(known_files) - deleted_rels
            for rel in sorted(stray):
                conn.execute("BEGIN IMMEDIATE")
                try:
                    conn.execute("DELETE FROM records WHERE file = ?", (rel,))
                    conn.commit()
                except Exception:
                    conn.rollback()

            for idx, (rel, path) in enumerate(sources.items(), 1):
                if rel in missing_during_scan or rel not in disk_stats:
                    continue
                mtime, size = disk_stats[rel]
                if not was_full and known_files.get(rel) == (mtime, size):
                    files_skipped += 1
                    continue

                _progress(
                    progress,
                    f"در حال ایندکس فایل {idx}/{total_files}: {rel}",
                )
                file_rows = 0
                batches: list[tuple] = []
                conn.execute("BEGIN IMMEDIATE")
                try:
                    conn.execute("DELETE FROM records WHERE file = ?", (rel,))
                    for tup in _iter_source_file(path, rel):
                        batches.append(tup)
                        if len(batches) >= BATCH_SIZE:
                            conn.executemany(_INSERT_SQL, batches)
                            file_rows += len(batches)
                            batches.clear()
                    if batches:
                        conn.executemany(_INSERT_SQL, batches)
                        file_rows += len(batches)
                        batches.clear()
                    # Re-stat after reading: only mark up-to-date if file did not change mid-read.
                    try:
                        st_after = path.stat()
                        final_mtime, final_size = float(st_after.st_mtime), int(st_after.st_size)
                    except OSError:
                        final_mtime, final_size = mtime, size
                    if (final_mtime, final_size) != (mtime, size):
                        raise RuntimeError("فایل هنگام خواندن تغییر کرد؛ در اجرای بعدی دوباره ایندکس می‌شود")
                    conn.execute(
                        "INSERT INTO files(path, mtime, size, rows, indexed_at) VALUES (?, ?, ?, ?, ?) "
                        "ON CONFLICT(path) DO UPDATE SET mtime=excluded.mtime, size=excluded.size, "
                        "rows=excluded.rows, indexed_at=excluded.indexed_at",
                        (rel, mtime, size, file_rows, time.time()),
                    )
                    conn.commit()
                    files_indexed += 1
                    rows_indexed += file_rows
                except Exception as exc:
                    conn.rollback()
                    err_msg = f"{rel}: {type(exc).__name__}: {exc}"
                    errors.append(err_msg[:500])
                    _progress(progress, f"خطا در فایل {rel} — از بقیهٔ فایل‌ها ادامه می‌شود.")
                    continue

            # Persist current schema marker and last build timestamp.
            now_ts = time.time()
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    "INSERT OR REPLACE INTO meta(key, value) VALUES ('schema_version', ?)",
                    (str(SCHEMA_VERSION),),
                )
                conn.execute(
                    "INSERT OR REPLACE INTO meta(key, value) VALUES ('last_build', ?)",
                    (str(now_ts),),
                )
                conn.commit()
            except Exception:
                conn.rollback()

            if xls_count:
                errors.append(
                    f"{xls_count} فایل با فرمت قدیمی .xls رد شد؛ آن‌ها را به .xlsx تبدیل کنید."
                )

            total_rows = int(conn.execute("SELECT COUNT(*) FROM records").fetchone()[0])
        finally:
            try:
                conn.execute("PRAGMA synchronous = NORMAL")
            except sqlite3.Error:
                pass
            conn.close()

        _READY_CACHE.discard((str(index_path.resolve()), str(SCHEMA_VERSION)))
        _READY_CACHE.add((str(index_path.resolve()), str(SCHEMA_VERSION)))
        duration = round(time.monotonic() - start, 3)
        summary = {
            "files_total": total_files,
            "files_indexed": files_indexed,
            "files_skipped": files_skipped,
            "files_removed": files_removed,
            "files_failed": len(errors),
            "rows_indexed": rows_indexed,
            "rows": rows_indexed,
            "total_rows": total_rows,
            "duration": duration,
            "rebuilt_full": was_full,
            "errors": errors,
            "index_path": str(index_path),
        }
        _progress(progress, f"پایان ایندکس: {total_rows:,} ردیف در ایندکس.")
        return summary


def _ensure_index() -> Path:
    index_path = config.get_config().db_index_path()
    if _schema_matches(index_path):
        return index_path
    rebuild(full=not index_path.exists())
    return index_path


# ---------------------------------------------------------------------------
# Search API
# ---------------------------------------------------------------------------

_SELECT_COLS = (
    "r.id, r.file, r.row_num, r.source_table, r.data_json, "
    "r.phone, r.phone2, r.name, r.email"
)


def _limit_value(limit: int | None) -> int:
    lim = config.get_config().search_limit if limit is None else int(limit)
    return max(0, lim)


def _rows_to_dicts(rows: Iterable[sqlite3.Row], match_type: str) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for r in rows:
        # Columns: id(0), file(1), row_num(2), source_table(3), data_json(4), phone(5), phone2(6), name(7), email(8)
        try:
            fields = json.loads(r[4])
            if not isinstance(fields, dict):
                fields = {}
        except (ValueError, TypeError):
            fields = {}
        out: dict[str, Any] = dict(fields)
        out.update(
            {
                "file": r[1],
                "row": int(r[2]),
                "source_table": r[3] or "",
                "phone": r[5] or "",
                "phone2": r[6] or "",
                "name": r[7] or "",
                "email": r[8] or "",
                "fields": fields,
                "match_type": match_type,
                "match_label": MATCH_LABELS.get(match_type, match_type),
                "approximate": match_type == "phone_tail",
            }
        )
        results.append(out)
    return results


def _extract_phone_canon(query: str) -> tuple[str, str]:
    """Return (canonical_or_empty, nine_digit_tail_or_empty)."""
    raw = str(query or "").strip()
    canon = normalize_phone(raw)
    eng = to_english_digits(raw)
    digits_only = "".join(ch for ch in eng if ch.isdigit())
    clean_chars = "".join(ch for ch in eng if ch.isdigit() or ch in "+()-. \t\n\r")
    direct_tail = ""
    if (
        clean_chars == eng
        and len(digits_only) == 9
        and (raw.startswith("0") or not canon)
    ):
        direct_tail = digits_only
    if not canon:
        # Try numbers embedded in a short phrase.
        for m in _PHONE_SEARCH_RE.finditer(eng):
            cand = normalize_phone(m.group(0))
            if cand:
                canon = cand
                break
    tail = direct_tail or (canon[-9:] if len(canon) >= 11 else "")
    return canon, tail


def search_phone(query: object, limit: int | None = None) -> list[dict[str, Any]]:
    """Search phone numbers by exact canonical match, then 9-digit tail fallback."""
    lim = _limit_value(limit)
    if lim == 0 or query is None:
        return []
    canon, tail = _extract_phone_canon(str(query))
    if not canon and not tail:
        return []

    index_path = _ensure_index()
    conn = _open_ro(index_path)
    try:
        if canon:
            rows = conn.execute(
                f"SELECT {_SELECT_COLS} FROM records r "
                "WHERE r.phone = ? OR r.phone2 = ? LIMIT ?",
                (canon, canon, lim),
            ).fetchall()
            if rows:
                return _rows_to_dicts(rows, "phone_exact")

        if tail and len(tail) == 9:
            rows = conn.execute(
                f"SELECT {_SELECT_COLS} FROM records r "
                "WHERE r.phone_tail = ? LIMIT ?",
                (tail, lim),
            ).fetchall()
            if rows:
                return _rows_to_dicts(rows, "phone_tail")
        return []
    except sqlite3.Error:
        return []
    finally:
        conn.close()


def _prefix_upper(prefix: str) -> str:
    chars = list(prefix)
    for i in range(len(chars) - 1, -1, -1):
        o = ord(chars[i])
        if o < 0x10FFFF:
            return "".join(chars[:i]) + chr(o + 1)
    return prefix + "\uffff"


def _fts_query(query_norm: str) -> str:
    tokens = _FTS_TOKEN_RE.findall(query_norm)[:12]
    tokens = [t[:64] for t in tokens if t]
    if not tokens:
        return ""
    if len(query_norm) < 2 and all(len(t) < 2 for t in tokens):
        return ""
    return " AND ".join(f'"{t}"*' for t in tokens)


def search_text(query: object, limit: int | None = None) -> list[dict[str, Any]]:
    """Waterfall search: email exact -> name exact -> prefix -> FTS5 -> contains."""
    lim = _limit_value(limit)
    if lim == 0 or query is None:
        return []
    q_raw = str(query).strip()
    q_norm = normalize_text(q_raw)
    if not q_norm:
        return []

    index_path = _ensure_index()
    conn = _open_ro(index_path)
    try:
        # 1) Email exact.
        if "@" in q_norm:
            em = normalize_email(q_norm)
            rows = conn.execute(
                f"SELECT {_SELECT_COLS} FROM records r WHERE r.email = ? LIMIT ?",
                (em, lim),
            ).fetchall()
            if rows:
                return _rows_to_dicts(rows, "email_exact")

        # 2) Name exact.
        rows = conn.execute(
            f"SELECT {_SELECT_COLS} FROM records r WHERE r.name_norm = ? LIMIT ?",
            (q_norm, lim),
        ).fetchall()
        if rows:
            return _rows_to_dicts(rows, "name_exact")

        # 3) Name prefix (indexed range on normalized name).
        rows = conn.execute(
            f"SELECT {_SELECT_COLS} FROM records r "
            "WHERE r.name_norm >= ? AND r.name_norm < ? LIMIT ?",
            (q_norm, _prefix_upper(q_norm), lim),
        ).fetchall()
        if rows:
            return _rows_to_dicts(rows, "name_prefix")

        # 4) FTS5 prefix tokens.
        fts_q = _fts_query(q_norm)
        if fts_q:
            try:
                rows = conn.execute(
                    f"SELECT {_SELECT_COLS} FROM records r "
                    "JOIN records_fts ON records_fts.rowid = r.id "
                    "WHERE records_fts MATCH ? LIMIT ?",
                    (fts_q, lim),
                ).fetchall()
                if rows:
                    return _rows_to_dicts(rows, "fts")
            except sqlite3.OperationalError:
                # Malformed FTS query must never leak SQL syntax errors to callers.
                pass

        # 5) Substring contains fallback (substring inside names, emails, other text).
        if len(q_norm) >= 2:
            like = q_norm
            rows = conn.execute(
                f"SELECT {_SELECT_COLS} FROM records r "
                "WHERE instr(r.name_norm, ?) > 0 OR instr(r.email, ?) > 0 "
                "OR instr(r.body_norm, ?) > 0 LIMIT ?",
                (like, like, like, lim),
            ).fetchall()
            if rows:
                return _rows_to_dicts(rows, "contains")
        return []
    except sqlite3.Error:
        return []
    finally:
        conn.close()


def status() -> dict[str, Any]:
    """Index health and statistics without modifying files."""
    cfg = config.get_config()
    index_path = cfg.db_index_path()
    sources = _scan_sources()
    info = {
        "index_exists": index_path.exists(),
        "ready": _schema_matches(index_path),
        "schema_version": SCHEMA_VERSION,
        "db_dir": str(cfg.db_dir_path()),
        "index_path": str(index_path),
        "files": 0,
        "files_count": 0,
        "source_files": len(sources),
        "rows": 0,
        "total_rows": 0,
        "size_bytes": 0,
        "size_mb": 0.0,
        "last_build": None,
        "last_build_ts": None,
        "file_details": [],
    }
    if index_path.exists():
        try:
            info["size_bytes"] = index_path.stat().st_size
            info["size_mb"] = round(info["size_bytes"] / (1024 * 1024), 2)
        except OSError:
            pass
    try:
        conn = _open_ro(index_path) if index_path.exists() else None
    except sqlite3.Error:
        conn = None
    if conn is not None:
        try:
            row = conn.execute(
                "SELECT value FROM meta WHERE key = 'last_build'"
            ).fetchone()
            if row:
                info["last_build_ts"] = float(row[0])
                info["last_build"] = datetime.fromtimestamp(
                    float(row[0])
                ).strftime("%Y-%m-%d %H:%M:%S")
            file_rows = conn.execute(
                "SELECT path, rows, size FROM files ORDER BY path"
            ).fetchall()
            info["files"] = len(file_rows)
            info["files_count"] = len(file_rows)
            info["file_details"] = [
                {
                    "file": r[0],
                    "rows": int(r[1]),
                    "size_bytes": int(r[2]),
                    "size_kb": round(int(r[2]) / 1024, 1),
                }
                for r in file_rows
            ]
            info["total_rows"] = int(
                conn.execute("SELECT COUNT(*) FROM records").fetchone()[0]
            )
            info["rows"] = info["total_rows"]
        except sqlite3.Error:
            pass
        finally:
            conn.close()
    return info


def indexed_counts() -> tuple[int, int]:
    """Return (total_rows, indexed_files) from the index quickly without scanning DB_DIR."""
    index_path = config.get_config().db_index_path()
    if not index_path.exists():
        return (0, 0)
    conn = None
    try:
        uri = index_path.resolve().as_uri() + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=2.0)
        row = conn.execute("SELECT COUNT(*) FROM records").fetchone()
        frow = conn.execute("SELECT COUNT(*) FROM files").fetchone()
        total_rows = int(row[0]) if row else 0
        total_files = int(frow[0]) if frow else 0
        return (total_rows, total_files)
    except (sqlite3.Error, OSError):
        return (0, 0)
    finally:
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass


def list_sources() -> dict[str, Path]:
    """Mapping of relative source file path -> full Path for supported files."""
    return dict(_scan_sources())


def search_any(query: object, limit: int | None = None) -> list[dict[str, Any]]:
    """Search phone-like queries by phone and other queries by text."""
    q = str(query or "").strip()
    if not q:
        return []
    if looks_like_phone(q, min_digits=7) or normalize_phone(q):
        return search_phone(q, limit)
    return search_text(q, limit)


# Common aliases used by integrations/tests.
rebuild_index = rebuild
search = search_text
get_status = status
