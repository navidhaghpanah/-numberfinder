from __future__ import annotations

import asyncio
from types import SimpleNamespace

from telethon.errors import FloodWaitError
from telethon.tl.functions.contacts import DeleteContactsRequest, ImportContactsRequest
from telethon.tl.types import User

import lookup


class FakeTelethonClient:
    def __init__(self, responses=None, authorized=True, connect_ok=True):
        self.responses = list(responses or [])
        self.authorized = authorized
        self.connect_ok = connect_ok
        self.calls = []
        self.connected = False
        self.disconnected = False
        self.start_called = False

    def is_connected(self):
        return self.connected

    async def connect(self):
        if not self.connect_ok:
            raise RuntimeError("network blocked")
        self.connected = True
        self.disconnected = False

    async def disconnect(self):
        self.connected = False
        self.disconnected = True

    async def is_user_authorized(self):
        return self.authorized

    async def start(self, *args, **kwargs):
        self.start_called = True
        raise AssertionError("lookup must never call interactive start()")

    async def __call__(self, req):
        self.calls.append(req)
        if isinstance(req, DeleteContactsRequest):
            assert len(req.id) > 0  # never issue an empty DeleteContactsRequest
            return True
        item = self.responses.pop(0) if self.responses else SimpleNamespace(users=[])
        if isinstance(item, Exception):
            raise item
        return item


def _user(uid=4242, username="sampleuser"):
    return User(
        id=uid,
        access_hash=777888,
        first_name="Test",
        last_name="Person",
        username=username,
        phone="9123456789",
    )


def test_disabled_without_api_credentials(isolated_cfg):
    svc = lookup.TelegramLookup()
    res = asyncio.run(svc.find("09123456789"))
    assert res["status"] == "disabled" and res["available"] is False and res["found"] is None


def test_missing_session_file_does_not_construct_client(isolated_cfg):
    isolated_cfg.api_id = 123
    isolated_cfg.api_hash = "abc"
    # session file not created in tmp path
    called = []

    def factory():
        called.append(True)
        raise AssertionError("client should not be built before login.py session exists")

    svc = lookup.TelegramLookup(client_factory=factory)
    res = asyncio.run(svc.find("09123456789"))
    assert res["status"] == "no_session"
    assert called == []


def test_unauthorized_session_disconnects_without_prompt(isolated_cfg):
    fake = FakeTelethonClient(authorized=False)
    svc = lookup.TelegramLookup(client=fake)
    res = asyncio.run(svc.find("09123456789"))
    assert res["status"] == "session_unauthorized"
    assert fake.disconnected is True
    assert fake.start_called is False


def test_found_user_returns_details_and_deletes_contact(isolated_cfg):
    fake = FakeTelethonClient([SimpleNamespace(users=[_user()])])
    svc = lookup.TelegramLookup(client=fake)
    res = asyncio.run(svc.find("+989123456789"))

    assert res["status"] == "found" and res["found"] is True and res["available"] is True
    assert res["user_id"] == 4242 and res["username"] == "sampleuser"
    assert res["first_name"] == "Test" and res["last_name"] == "Person"

    kinds = [type(c) for c in fake.calls]
    assert ImportContactsRequest in kinds and DeleteContactsRequest in kinds
    imp = next(c for c in fake.calls if isinstance(c, ImportContactsRequest))
    assert imp.contacts[0].phone == "989123456789"  # digits international format


def test_not_found_is_not_overclaimed(isolated_cfg):
    fake = FakeTelethonClient([SimpleNamespace(users=[])])
    svc = lookup.TelegramLookup(client=fake)
    res = asyncio.run(svc.find("09123456789"))
    assert res["status"] == "not_found" and res["found"] is False and res["available"] is True
    assert "حریم خصوصی" in res["note"]
    # Deleting an empty contact list is skipped safely.
    assert not any(isinstance(c, DeleteContactsRequest) for c in fake.calls)


def test_cleanup_runs_in_finally_even_on_formatting_error(isolated_cfg):
    class BrokenUser:
        is_self = False
        id = 77
        access_hash = 123

        def __getattr__(self, item):
            if item == "first_name":
                raise RuntimeError("unexpected attribute failure")
            raise AttributeError(item)

    fake = FakeTelethonClient([SimpleNamespace(users=[BrokenUser()])])
    svc = lookup.TelegramLookup(client=fake)
    res = asyncio.run(svc.find("09123456789"))
    assert res["status"] == "error"
    assert any(isinstance(c, DeleteContactsRequest) for c in fake.calls)


def test_flood_wait_retry_and_limit(isolated_cfg, monkeypatch):
    flood_short = FloodWaitError(None, capture=1)
    fake = FakeTelethonClient([flood_short, SimpleNamespace(users=[_user(99)])])
    svc = lookup.TelegramLookup(client=fake)

    slept = []

    async def fake_sleep(s):
        slept.append(s)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    res = asyncio.run(svc.find("09123456789"))
    assert res["status"] == "found" and slept and slept[0] >= 1

    flood_long = FloodWaitError(None, capture=500)  # above LOOKUP_MAX_FLOOD_WAIT=10
    fake2 = FakeTelethonClient([flood_long])
    svc2 = lookup.TelegramLookup(client=fake2)
    res2 = asyncio.run(svc2.find("09123456789"))
    assert res2["status"] == "flood_wait" and res2["wait_seconds"] == 500


def test_network_connect_failure_returns_unavailable(isolated_cfg):
    fake = FakeTelethonClient(connect_ok=False)
    svc = lookup.TelegramLookup(client=fake)
    res = asyncio.run(svc.find("09123456789"))
    assert res["status"] == "unavailable" and res["available"] is False
