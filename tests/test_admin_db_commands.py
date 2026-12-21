"""Regression tests for admin /rebuild summary ordering and /dbstatus error replies."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from aiogram.filters import CommandObject

import bot
import dbsearch


class _AdminMsg:
    def __init__(self, user_id: int = 9001):
        self.text = "/rebuild"
        self.from_user = SimpleNamespace(id=user_id)
        self.chat = SimpleNamespace(type="private", id=user_id)
        self.edits: list[str] = []
        self.sent: list[str] = []
        self.status_msg = SimpleNamespace(edit_text=self._edit)

    async def answer(self, text: str | None = None, **kwargs):
        self.sent.append(text or "")
        return self.status_msg

    async def _edit(self, text: str | None = None, **kwargs) -> None:
        t = text or ""
        # Simulate slow network for the progress edit so late tasks land last on the buggy version.
        if t.startswith("پایان"):
            await asyncio.sleep(0.05)
        self.edits.append(t)


def test_rebuild_progress_never_overwrites_final_summary(isolated_cfg, monkeypatch) -> None:
    monkeypatch.setattr(bot, "_run_auto_extract", lambda: None)

    def fake_rebuild(full: bool = False, progress=None):
        if progress is not None:
            progress("پایان ایندکس: 0 ردیف در ایندکس.")
        return {
            "total_rows": 0,
            "files_indexed": 0,
            "files_skipped": 0,
            "files_removed": 0,
            "duration": 0.01,
            "errors": [],
        }

    monkeypatch.setattr(dbsearch, "rebuild", fake_rebuild)
    msg = _AdminMsg(user_id=isolated_cfg.admin_ids and next(iter(isolated_cfg.admin_ids)) or 9001)

    async def run_and_drain() -> None:
        await bot.cmd_rebuild(msg, CommandObject(command="rebuild", args=None))
        await asyncio.sleep(0.15)

    asyncio.run(run_and_drain())
    assert msg.edits, f"Expected rebuild to edit status message, got sent={msg.sent}"
    final_txt = msg.edits[-1]
    assert "انجام شد" in final_txt, f"Final progress overwrote summary! Last edit: {final_txt!r}\nAll: {msg.edits}"
    assert "خالی" in final_txt and "0 ردیف" in final_txt
    assert str(isolated_cfg.db_dir_path()) in final_txt


def test_dbstatus_always_replies_even_when_status_raises(isolated_cfg, monkeypatch) -> None:
    def broken_status():
        raise OSError("simulated I/O problem")

    monkeypatch.setattr(dbsearch, "status", broken_status)

    class _Plain:
        def __init__(self) -> None:
            self.from_user = SimpleNamespace(id=next(iter(isolated_cfg.admin_ids)))
            self.chat = SimpleNamespace(type="private", id=1)
            self.sent: list[str] = []

        async def answer(self, text: str | None = None, **kwargs) -> None:
            self.sent.append(text or "")

    m = _Plain()
    asyncio.run(bot.cmd_dbstatus(m))  # Must not raise out to aiogram (which would stay silent).
    assert len(m.sent) == 1
    assert "/dbstatus" in m.sent[0]
