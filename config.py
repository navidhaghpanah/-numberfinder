"""Configuration for NumberFinder (loaded from environment and .env).

Importing this module never requires a BOT_TOKEN, so tests and offline tools can
import it safely.  Sensitive values are never printed by this module.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent


def resolve_path(value: str | os.PathLike[str], base: Path | None = None) -> Path:
    """Resolve a configured path; relative paths are anchored at the project root."""
    p = Path(value).expanduser()
    if p.is_absolute():
        return p
    return ((base or BASE_DIR) / p).resolve()


def _int_env(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw.strip(), 10)
    except ValueError:
        return default


def _float_env(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return float(raw.strip())
    except ValueError:
        return default


def _bool_env(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on", "بله"}


def _passwords_env() -> list[str]:
    """Read ARCHIVE_PASSWORD (single, may contain commas) and ARCHIVE_PASSWORDS (list)."""
    out: list[str] = []
    single = os.getenv("ARCHIVE_PASSWORD", "").strip()
    if single:
        out.append(single)
    multi = os.getenv("ARCHIVE_PASSWORDS", "")
    for part in re.split(r"[,;\n]", multi):
        p = part.strip()
        if p and p not in out:
            out.append(p)
    return out


def _ids_env(name: str) -> set[int]:
    raw = os.getenv(name, "")
    out: set[int] = set()
    for part in raw.replace(";", ",").split(","):
        part = part.strip()
        if not part:
            continue
        try:
            out.add(int(part, 10))
        except ValueError:
            continue
    return out


@dataclass
class Config:
    bot_token: str = ""
    api_id: int = 0
    api_hash: str = ""
    admin_ids: set[int] = field(default_factory=set)
    allowed_user_ids: set[int] = field(default_factory=set)
    allow_group_queries: bool = False
    admin_unlimited: bool = True

    daily_limit: int = 50
    batch_max: int = 10
    batch_delay: float = 2.0
    default_region: str = "IR"

    session_name: str = "lookup_session"
    db_dir: str = "data"
    db_index: str = "localindex.db"
    bot_db: str = "bot.db"
    search_limit: int = 5
    timezone: str = "Asia/Tehran"

    lookup_max_flood_wait: int = 60
    lookup_retries: int = 2

    web_host: str = "127.0.0.1"
    web_port: int = 8080
    web_token: str = ""
    web_max_upload_mb: int = 200
    web_allow_framing: bool = False

    auto_extract: bool = True
    archive_passwords: list[str] = field(default_factory=list)

    @classmethod
    def from_env(
        cls,
        *,
        load_env: bool = True,
        dotenv_path: str | os.PathLike[str] | None = None,
    ) -> "Config":
        if load_env:
            load_dotenv(dotenv_path or (BASE_DIR / ".env"), override=False)

        api_id = _int_env("API_ID", 0)
        return cls(
            bot_token=os.getenv("BOT_TOKEN", "").strip(),
            api_id=max(0, api_id),
            api_hash=os.getenv("API_HASH", "").strip(),
            admin_ids=_ids_env("ADMIN_IDS"),
            allowed_user_ids=_ids_env("ALLOWED_USER_IDS"),
            allow_group_queries=_bool_env("ALLOW_GROUP_QUERIES", False),
            admin_unlimited=_bool_env("ADMIN_UNLIMITED", True),
            daily_limit=_int_env("DAILY_LIMIT", 50),
            batch_max=max(1, _int_env("BATCH_MAX", 10)),
            batch_delay=max(0.0, _float_env("BATCH_DELAY", 2.0)),
            default_region=(os.getenv("DEFAULT_REGION", "IR").strip() or "IR").upper(),
            session_name=os.getenv("SESSION_NAME", "lookup_session").strip() or "lookup_session",
            db_dir=os.getenv("DB_DIR", "data").strip() or "data",
            db_index=os.getenv("DB_INDEX", "localindex.db").strip() or "localindex.db",
            bot_db=os.getenv("BOT_DB", "bot.db").strip() or "bot.db",
            search_limit=max(1, _int_env("SEARCH_LIMIT", 5)),
            timezone=os.getenv("TIMEZONE", "Asia/Tehran").strip() or "Asia/Tehran",
            lookup_max_flood_wait=max(0, _int_env("LOOKUP_MAX_FLOOD_WAIT", 60)),
            lookup_retries=max(0, _int_env("LOOKUP_RETRIES", 2)),
            web_host=os.getenv("WEB_HOST", "127.0.0.1").strip() or "127.0.0.1",
            web_port=_int_env("WEB_PORT", 8080),
            web_token=os.getenv("WEB_TOKEN", "").strip(),
            web_max_upload_mb=max(1, _int_env("WEB_MAX_UPLOAD_MB", 200)),
            web_allow_framing=_bool_env("WEB_ALLOW_FRAMING", False),
            auto_extract=_bool_env("AUTO_EXTRACT", True),
            archive_passwords=_passwords_env(),
        )

    def session_base(self) -> Path:
        """Path passed to Telethon, without the trailing ``.session`` suffix."""
        raw = str(resolve_path(self.session_name))
        if raw.endswith(".session"):
            raw = raw[: -len(".session")]
        return Path(raw)

    def session_file(self) -> Path:
        return Path(f"{self.session_base()}.session")

    def db_dir_path(self) -> Path:
        return resolve_path(self.db_dir)

    def db_index_path(self) -> Path:
        return resolve_path(self.db_index)

    def bot_db_path(self) -> Path:
        return resolve_path(self.bot_db)


cfg = Config.from_env()


def get_config() -> Config:
    """Return the active config object (indirection helps tests and reloads)."""
    return cfg
