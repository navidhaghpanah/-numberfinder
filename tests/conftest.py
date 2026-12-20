from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import config as config_module
import dbsearch
from scripts.make_samples import generate_samples, sample_records


@pytest.fixture()
def isolated_cfg(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    cfg = config_module.Config(
        bot_token="",
        api_id=0,
        api_hash="",
        admin_ids={9001},
        allowed_user_ids=set(),
        allow_group_queries=False,
        admin_unlimited=False,
        daily_limit=5,
        batch_max=3,
        batch_delay=0.0,
        default_region="IR",
        session_name=str(tmp_path / "sessions" / "lookup_session"),
        db_dir=str(data_dir),
        db_index=str(tmp_path / "index" / "localindex.db"),
        bot_db=str(tmp_path / "runtime" / "bot.db"),
        search_limit=5,
        timezone="UTC",
        lookup_max_flood_wait=10,
        lookup_retries=1,
        web_host="127.0.0.1",
        web_port=0,
        web_token="",
        web_max_upload_mb=5,
    )
    monkeypatch.setattr(config_module, "cfg", cfg)
    dbsearch._READY_CACHE.clear()
    yield cfg
    dbsearch._READY_CACHE.clear()


class FakeSent:
    def __init__(self, owner: "FakeMessage"):
        self.owner = owner
        self.edit_text = AsyncMock(side_effect=self._edit)

    async def _edit(self, text=None, **kwargs):
        self.owner.edited.append(text if text is not None else "")
        return self


class FakeMessage:
    def __init__(self, text: str | None = "", user_id: int = 1001, chat_type: str = "private"):
        self.text = text
        self.message_id = 1
        self.from_user = SimpleNamespace(id=user_id, is_bot=False, first_name="Tester")
        self.chat = SimpleNamespace(
            id=user_id if chat_type == "private" else -100123456,
            type=chat_type,
        )
        self.sent_texts: list[str] = []
        self.edited: list[str] = []
        self.contact_cards: list[dict] = []
        self.reply_to_message = None
        self.answer = AsyncMock(side_effect=self._answer)
        self.answer_contact = AsyncMock(side_effect=self._contact)

    async def _answer(self, text=None, *args, **kwargs):
        self.sent_texts.append("" if text is None else str(text))
        return FakeSent(self)

    async def _contact(self, *args, **kwargs):
        if kwargs:
            self.contact_cards.append(kwargs)
        elif args and isinstance(args[0], dict):
            self.contact_cards.append(args[0])
        else:
            self.contact_cards.append({"args": args})
        return SimpleNamespace(message_id=99)


@pytest.fixture()
def make_msg():
    def _factory(text: str | None = "", user_id: int = 1001, chat_type: str = "private") -> FakeMessage:
        return FakeMessage(text=text, user_id=user_id, chat_type=chat_type)

    return _factory


@pytest.fixture()
def seeded(isolated_cfg):
    generate_samples(isolated_cfg.db_dir_path())
    summary = dbsearch.rebuild(full=True)
    assert summary["total_rows"] > 0 and not summary["errors"]
    return sample_records()
