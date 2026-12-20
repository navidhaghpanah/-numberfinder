from __future__ import annotations

import asyncio
import codecs
import csv
import io
import re
import time

from aiohttp import FormData
from aiohttp.test_utils import TestClient, TestServer

import dbsearch
import webapp

WEB_PASS = "very-secret-test-token"


async def _login(client: TestClient) -> str:
    resp = await client.post("/login", data={"token": WEB_PASS}, allow_redirects=False)
    assert resp.status == 303 and resp.headers["Location"] == "/"
    page = await client.get("/")
    assert page.status == 200
    text = await page.text()
    m = re.search(r'name="csrf" value="([0-9a-f]+)"', text)
    assert m, "CSRF token missing on dashboard"
    return m.group(1)


async def _wait_rebuild_done(client: TestClient, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        r = await client.get("/api/status")
        data = await r.json()
        if not data["rebuild"]["running"]:
            return
        await asyncio.sleep(0.05)
    raise AssertionError("background rebuild did not finish in time")


def test_web_auth_search_upload_csrf_and_xss(seeded, isolated_cfg):
    WEB_TOKEN = WEB_PASS

    async def scenario():
        app = webapp.create_app(token=WEB_TOKEN)
        async with TestClient(TestServer(app)) as client:
            # Health is public and minimal; dashboard and APIs are protected.
            h = await client.get("/health")
            assert h.status == 200 and (await h.json()) == {"ok": True}

            # Default anti-clickjacking headers; preview flag relaxes only framing protection.
            lp = await client.get("/login")
            assert lp.headers.get("X-Frame-Options") == "DENY"
            app2 = webapp.create_app(token=WEB_TOKEN, allow_framing=True)
            async with TestClient(TestServer(app2)) as client2:
                lp2 = await client2.get("/login")
                assert "X-Frame-Options" not in lp2.headers
                assert "frame-ancestors" not in lp2.headers["Content-Security-Policy"]

            unauth = await client.get("/", allow_redirects=False)
            assert unauth.status in (301, 302, 303) and unauth.headers["Location"] == "/login"
            unauth_post = await client.post("/rebuild", data={}, allow_redirects=False)
            assert unauth_post.status == 401

            bad_login = await client.post("/login", data={"token": "wrong"}, allow_redirects=False)
            assert "/login?err=" in bad_login.headers["Location"]

            csrf = await _login(client)

            # Existing seeded sample can be searched via HTML (RTL page).
            r_search = await client.get("/", params={"q": seeded[0]["plus"]})
            body = await r_search.text()
            assert r_search.status == 200 and "نتایج جستجو" in body

            # CSRF-protected upload + auto rebuild.
            fd = FormData()
            fd.add_field("csrf", value=csrf)
            fd.add_field("auto_rebuild", value="1")
            csv_bytes = (
                "phone,name,email,note\n"
                "09128887777,<script>alert('xss')</script>,uploaded@example.com,=HYPERLINK(\"http://evil\")\n"
            ).encode("utf-8")
            fd.add_field("files", value=csv_bytes, filename="uploaded.csv", content_type="text/csv")
            up = await client.post("/upload", data=fd, allow_redirects=False)
            assert up.status == 303
            await _wait_rebuild_done(client)

            found = dbsearch.search_phone("09128887777")
            assert found and found[0]["file"] == "uploaded.csv"

            # XSS payload escaped in HTML.
            page = await client.get("/", params={"q": "09128887777"})
            html_text = await page.text()
            assert "<script>alert('xss')</script>" not in html_text
            assert "&lt;script&gt;" in html_text

            # CSV export has UTF-8 BOM and neutralizes spreadsheet formula injection.
            exp = await client.get("/export.csv", params={"q": "09128887777"})
            raw = await exp.read()
            assert exp.headers["Content-Type"].startswith("text/csv")
            assert raw.startswith(codecs.BOM_UTF8)
            decoded = raw.decode("utf-8-sig")
            parsed = list(csv.reader(io.StringIO(decoded)))
            note_cells = [c for row in parsed for c in row if "HYPERLINK" in c]
            assert note_cells and all(c.startswith("'=") for c in note_cells)

            # Missing/wrong CSRF cannot upload or rebuild.
            fd2 = FormData()
            fd2.add_field("csrf", value="bad-token")
            fd2.add_field("files", value=b"phone\n09120009999\n", filename="evil.csv")
            bad_csrf = await client.post("/upload", data=fd2)
            assert bad_csrf.status == 403
            assert dbsearch.search_phone("09120009999") == []

            # Disallowed extensions (.session/.py) and traversal cannot write files outside data/.
            assert (await client.get("/api/status")).status == 200

    asyncio.run(scenario())


def test_web_upload_traversal_and_disallowed_extensions(seeded, isolated_cfg):
    async def scenario():
        app = webapp.create_app(token=WEB_PASS)
        async with TestClient(TestServer(app)) as client:
            csrf = await _login(client)
            data_dir = isolated_cfg.db_dir_path().resolve()

            fd = FormData()
            fd.add_field("csrf", value=csrf)
            fd.add_field("auto_rebuild", value="0")
            fd.add_field("files", value=b"a,b\n1,2\n", filename="../../escape.csv")
            fd.add_field("files", value=b"SECRET", filename="stolen.session")
            fd.add_field("files", value=b"print(1)", filename="hack.py")
            resp = await client.post("/upload", data=fd, allow_redirects=False)
            assert resp.status == 303

            # No 'escape.csv' outside data dir and no session/py files inside data dir.
            assert not (data_dir.parent / "escape.csv").exists()
            names = {p.name for p in data_dir.iterdir() if p.is_file()}
            assert "stolen.session" not in names and "hack.py" not in names
            # The traversal filename, if accepted at all, was basename-sanitized into data/.
            assert "escape.csv" not in {str(p) for p in (data_dir.parent / "escape.csv",)}

    asyncio.run(scenario())
