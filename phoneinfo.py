"""Offline phone-number normalization and metadata (phonenumbers + IR prefix hints)."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from functools import lru_cache

import phonenumbers
from phonenumbers import PhoneNumberFormat, PhoneNumberType, carrier, geocoder

import config

_PERSIAN_DIGITS = "۰۱۲۳۴۵۶۷۸۹"
_ARABIC_DIGITS = "٠١٢٣٤٥٦٧٨٩"
DIGIT_TRANSLATE = str.maketrans(
    {ord(ch): str(i) for i, ch in enumerate(_PERSIAN_DIGITS)}
    | {ord(ch): str(i) for i, ch in enumerate(_ARABIC_DIGITS)}
)

# Characters commonly used as separators inside human-typed phone numbers.
_REMOVE_SEPARATORS = str.maketrans("", "", " \t\n\r\u200c\u200f()-.‒–—")

_TYPE_NAMES: dict[int, tuple[str, str]] = {
    getattr(PhoneNumberType, name): (machine, fa)
    for name, machine, fa in (
        ("FIXED_LINE", "fixed_line", "ثابت"),
        ("MOBILE", "mobile", "موبایل"),
        ("FIXED_LINE_OR_MOBILE", "fixed_line_or_mobile", "ثابت یا موبایل"),
        ("TOLL_FREE", "toll_free", "شماره رایگان (تماس رایگان برای تماس‌گیرنده)"),
        ("PREMIUM_RATE", "premium_rate", "پرمیوم‌ریت (تماس پولی ویژه)"),
        ("SHARED_COST", "shared_cost", "هزینه مشترک"),
        ("VOIP", "voip", "VOIP / اینترنتی"),
        ("PERSONAL_NUMBER", "personal_number", "شماره شخصی همراه"),
        ("PAGER", "pager", "پیجر"),
        ("UAN", "uan", "شماره UAN"),
        ("VOICEMAIL", "voicemail", "پست صوتی"),
        ("UNKNOWN", "unknown", "نامشخص"),
    )
    if hasattr(PhoneNumberType, name)
}

_COUNTRY_FA = {
    "IR": "ایران",
    "US": "ایالات متحده آمریکا",
    "CA": "کانادا",
    "GB": "بریتانیا",
    "DE": "آلمان",
    "FR": "فرانسه",
    "IT": "ایتالیا",
    "ES": "اسپانیا",
    "NL": "هلند",
    "TR": "ترکیه",
    "AE": "امارات",
    "AF": "افغانستان",
    "IQ": "عراق",
    "PK": "پاکستان",
    "AZ": "آذربایجان",
    "AM": "ارمنستان",
    "TM": "ترکمنستان",
    "RU": "روسیه",
    "UA": "اوکراین",
    "CN": "چین",
    "JP": "ژاپن",
    "KR": "کره جنوبی",
    "IN": "هند",
}

# Prefix estimates only (number portability means the prefix is not a guarantee).
_IR_CARRIER_PREFIXES: dict[str, str] = {}
for _p in (
    "0910", "0911", "0912", "0913", "0914", "0915", "0916", "0917", "0918", "0919",
):
    _IR_CARRIER_PREFIXES[_p] = "همراه اول (MCI)"
for _p in ("0900", "0901", "0902", "0903", "0904", "0905", "0935", "0936", "0937", "0938", "0939"):
    _IR_CARRIER_PREFIXES[_p] = "ایرانسل (Irancell)"
for _p in ("0920", "0921", "0922"):
    _IR_CARRIER_PREFIXES[_p] = "رایتل (Rightel)"


def to_english_digits(value: object) -> str:
    return str(value).translate(DIGIT_TRANSLATE)


@lru_cache(maxsize=256)
def region_calling_code(region: str) -> str:
    cc = phonenumbers.country_code_for_region((region or "IR").upper())
    return str(cc or "")


def looks_like_phone(text: object, *, min_digits: int = 10, max_digits: int = 15) -> bool:
    """Return True for strings that look like a single phone number.

    Rejects emails and alphabetic names so ordinary text searches are not treated
    as phone lookups.
    """
    if text is None:
        return False
    s = to_english_digits(text).strip()
    if s.lower().startswith("tel:"):
        s = s[4:].strip()
    if not s or "@" in s or any(ch.isalpha() for ch in s):
        return False
    if "+" in s[1:] or ("+" in s and not s.startswith("+")):
        return False
    digits = [ch for ch in s if ch.isascii() and ch.isdigit()]
    if not digits or not (min_digits <= len(digits) <= max_digits):
        return False
    allowed = set("0123456789+()-. \t\n\r")
    return all(ch in allowed for ch in s)


def normalize_phone(raw: object, region: str | None = None) -> str:
    """Fast, parse-free canonical digits without '+' (e.g. ``98912xxxxxxx``).

    - ``+98912...`` / ``0098912...`` -> ``98912...``
    - ``0912...`` (Iran region) -> ``98912...``
    - ``912...`` (10 digits, Iran region) -> ``98912...``

    Returns an empty string when the input is not plausibly a phone number
    (canonical length must be 10–15 digits).
    """
    if raw is None or isinstance(raw, bool):
        return ""

    if isinstance(raw, int):
        s = str(raw)
    elif isinstance(raw, float):
        if not raw.is_integer():
            return ""
        s = str(int(raw))
    else:
        s = to_english_digits(raw).strip()

    if not s:
        return ""
    if s.lower().startswith("tel:"):
        s = s[4:].strip()

    if s.endswith(".0") and s[:-2].replace("+", "", 1).isdigit():
        s = s[:-2]
    elif "e" in s.lower() and any(ch.isdigit() for ch in s):
        try:
            dec = Decimal(s)
            if dec == dec.to_integral_value():
                s = str(int(dec))
        except (InvalidOperation, ValueError, OverflowError):
            return ""

    plus = s.startswith("+")
    body = s[1:] if plus else s
    clean = body.translate(_REMOVE_SEPARATORS)
    if not clean or not clean.isascii() or not clean.isdigit():
        return ""

    from_idd = clean.startswith("00") and len(clean) >= 12
    international = plus or from_idd
    if from_idd:
        clean = clean[2:]

    reg = (region or config.cfg.default_region or "IR").upper()
    if reg == "IR":
        if international:
            canonical = clean
        elif clean.startswith("98") and 11 <= len(clean) <= 13:
            canonical = clean
        elif clean.startswith("0"):
            canonical = "98" + clean[1:]
        elif len(clean) == 10:
            canonical = "98" + clean
        else:
            canonical = clean
    else:
        cc = region_calling_code(reg)
        if international:
            canonical = clean
        elif cc and clean.startswith(cc) and len(clean) >= 11:
            canonical = clean
        else:
            national = clean[1:] if clean.startswith("0") and len(clean) > 10 else clean
            canonical = (cc + national) if cc else national

    if canonical.startswith("0"):
        canonical = canonical.lstrip("0")
    return canonical if 10 <= len(canonical) <= 15 and canonical[0] != "0" else ""


def canonical_display(canonical: str) -> str:
    canonical = str(canonical or "").lstrip("+")
    return f"+{canonical}" if canonical else ""


def _ir_prefix_carrier(num: phonenumbers.PhoneNumber) -> str:
    if num.country_code != 98:
        return ""
    digits = str(num.national_number)
    # Iranian mobile national significant part starts with 9 and has 10 digits.
    national4 = "0" + digits[:3] if len(digits) == 10 and digits.startswith("9") else ""
    return _IR_CARRIER_PREFIXES.get(national4, "")


def get_info(number: object, region: str | None = None) -> dict:
    """Offline phone report. Always returns a dictionary (never raises on bad input)."""
    raw = "" if number is None else str(number)
    reg = (region or config.cfg.default_region or "IR").upper()
    text = to_english_digits(raw).strip()
    result = {
        "input": raw,
        "parsed": False,
        "valid": False,
        "possible": False,
        "e164": "",
        "international": "",
        "national": "",
        "country_code": 0,
        "region_code": "",
        "country": "نامشخص",
        "country_en": "",
        "carrier": "نامشخص",
        "carrier_source": "unknown",
        "line_type": "unknown",
        "type": "نامشخص",
        "type_label": "نامشخص",
        "note": "",
    }
    if not text:
        result["note"] = "شماره خالی است."
        return result

    parsed = None
    try:
        parsed = phonenumbers.parse(text, reg)
    except phonenumbers.NumberParseException:
        canonical = normalize_phone(text, reg)
        if canonical:
            try:
                parsed = phonenumbers.parse("+" + canonical, "ZZ")
            except phonenumbers.NumberParseException:
                parsed = None

    canonical = normalize_phone(text, reg)
    if parsed is None:
        if canonical:
            result["e164"] = "+" + canonical
        result["note"] = "ساختار شماره قابل تجزیه نیست یا تعداد ارقامش معتبر نیست."
        return result

    result["parsed"] = True
    result["valid"] = bool(phonenumbers.is_valid_number(parsed))
    result["possible"] = bool(phonenumbers.is_possible_number(parsed))
    result["country_code"] = int(parsed.country_code or 0)
    region_code = phonenumbers.region_code_for_number(parsed) or ""
    result["region_code"] = region_code
    result["e164"] = phonenumbers.format_number(parsed, PhoneNumberFormat.E164)
    result["international"] = phonenumbers.format_number(
        parsed, PhoneNumberFormat.INTERNATIONAL
    )
    result["national"] = phonenumbers.format_number(parsed, PhoneNumberFormat.NATIONAL)

    try:
        result["country_en"] = geocoder.description_for_number(parsed, "en") or ""
    except Exception:
        result["country_en"] = ""
    result["country"] = _COUNTRY_FA.get(region_code) or result["country_en"] or (
        f"کد کشور +{result['country_code']}" if result["country_code"] else "نامشخص"
    )

    metadata_carrier = ""
    try:
        metadata_carrier = carrier.name_for_number(parsed, "fa") or carrier.name_for_number(parsed, "en") or ""
    except Exception:
        metadata_carrier = ""

    if metadata_carrier:
        result["carrier"] = metadata_carrier
        result["carrier_source"] = "metadata"
    else:
        ir_hint = _ir_prefix_carrier(parsed)
        if ir_hint:
            result["carrier"] = ir_hint
            result["carrier_source"] = "prefix"

    phone_type_key = int(phonenumbers.number_type(parsed))
    machine, fa = _TYPE_NAMES.get(phone_type_key, ("unknown", "نامشخص"))
    result["line_type"] = machine
    result["type"] = fa
    result["type_label"] = fa

    if result["carrier_source"] == "prefix":
        result["note"] = "اپراتور بر اساس پیش‌شماره تخمین زده شده؛ با انتقال‌پذیری شماره ممکن است متفاوت باشد."
    if not result["valid"]:
        result["note"] = (result["note"] + " " if result["note"] else "") + "طبق متادیتای phonenumbers این شماره کاملاً معتبر شناخته نشد."
    return result
