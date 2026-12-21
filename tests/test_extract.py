from __future__ import annotations

import asyncio
import io
import os
import stat
import tarfile
import zipfile
from pathlib import Path

import py7zr
import pyzipper
import rarfile
import zstandard as zstd
from aiohttp import FormData
from aiohttp.test_utils import TestClient, TestServer

import bot
import config as config_module
import dbsearch
import extract_data
import webapp
from tests.test_webapp import _login, _wait_rebuild_done

WEB_PASS = "very-secret-test-token"


def _make_zip(path: Path, members: dict[str, str]) -> Path:
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for arc, content in members.items():
            zf.writestr(arc, content.encode("utf-8"))
    return path


def _make_7z(path: Path, members: dict[str, str], base_dir: Path, password: str | None = None) -> Path:
    src_dir = base_dir / ("src7z_" + path.stem)
    src_dir.mkdir(parents=True, exist_ok=True)
    with py7zr.SevenZipFile(str(path), "w", password=password) as z:
        for arc, content in members.items():
            p = src_dir / (arc.replace("/", "_"))
            p.write_text(content, encoding="utf-8")
            z.write(p, arcname=arc)
    return path


def test_archive_kind_and_volume_rules():
    assert extract_data.archive_kind("a.zip") == "zip"
    assert extract_data.archive_kind("b.RAR") == "rar"
    assert extract_data.archive_kind("c.part1.rar") == "rar"
    assert extract_data.archive_kind("d.part01.RAR") == "rar"
    assert extract_data.archive_kind("e.7z") == "7z"
    assert extract_data.archive_kind("f.7z.001") == "7z_cli"
    assert extract_data.archive_kind("g.tar") == "tar"
    assert extract_data.archive_kind("h.tar.gz") == "tar"
    assert extract_data.archive_kind("i.TGZ") == "tar"
    assert extract_data.archive_kind("j.tar.bz2") == "tar"
    assert extract_data.archive_kind("k.tar.xz") == "tar"
    assert extract_data.archive_kind("l.tar.zst") == "tar"
    assert extract_data.archive_kind("m.gz") == "gz"
    assert extract_data.archive_kind("n.bz2") == "bz2"
    assert extract_data.archive_kind("o.xz") == "xz"
    assert extract_data.archive_kind("p.zst") == "zst"

    # Continuation volumes must never be opened standalone.
    assert extract_data.archive_kind("c.part2.rar") is None
    assert extract_data.archive_kind("c.part10.rar") is None
    assert extract_data.archive_kind("c.r00") is None
    assert extract_data.archive_kind("f.7z.002") is None

    # Data formats are not archives; archives are allowed for upload.
    assert not extract_data.is_archive_name("contacts.csv")
    assert extract_data.is_supported_upload_name("contacts.csv")
    assert extract_data.is_supported_upload_name("db_backup.zip")
    assert extract_data.is_supported_upload_name("big.rar")
    assert extract_data.is_supported_upload_name("pack.7z")
    assert not extract_data.is_supported_upload_name("lookup_session.session")
    assert not extract_data.is_supported_upload_name("script.py")
    assert not extract_data.is_supported_upload_name("old.xls")
    assert not extract_data.is_supported_upload_name(".secret.zip")


def test_find_archives_skips_hidden_and_volumes(tmp_path):
    bot_dir = tmp_path / "bot"
    bot_dir.mkdir()
    for fname in (
        "b.7z",
        "a.zip",
        "vols.part1.rar",
        "vols.part2.rar",
        "vols.part3.rar",
        "legacy.r00",
        ".hidden.zip",
        "normal.csv",
    ):
        (bot_dir / fname).write_bytes(b"dummy")
    for hidden in (".numberfinder", ".extract_tmp", ".venv"):
        d = bot_dir / hidden
        d.mkdir()
        (d / "should_not_see.zip").write_bytes(b"dummy")
    sub = bot_dir / "nested"
    sub.mkdir()
    (sub / "inner.tar.gz").write_bytes(b"dummy")

    found = [p.relative_to(bot_dir).as_posix() for p in extract_data.find_archives(bot_dir)]
    assert found == ["a.zip", "b.7z", "nested/inner.tar.gz", "vols.part1.rar"]


def test_extract_zip_7z_tar_and_searchable(isolated_cfg, tmp_path):
    data_dir = isolated_cfg.db_dir_path()
    src_dir = tmp_path / "fixture_sources"
    src_dir.mkdir()
    _make_zip(data_dir / "pack.zip", {"g1/zip_contacts.csv": "phone,name\n09121112233,زیپ‌شده\n"})
    _make_7z(
        data_dir / "pack.7z",
        {"seven_contacts.csv": "phone,name\n09124445566,سونز\n"},
        src_dir,
    )
    tar_src = src_dir / "tar_members"
    tar_src.mkdir()
    (tar_src / "t_contacts.tsv").write_text("phone\tname\n09127778899\tتار\n", encoding="utf-8")
    with tarfile.open(data_dir / "pack.tar.gz", "w:gz") as tf:
        tf.add(tar_src / "t_contacts.tsv", arcname="folder/t_contacts.tsv")

    summary = extract_data.extract_all()
    assert summary["archives_found"] == 3
    assert summary["extracted"] == 3 and summary["failed"] == 0 and summary["files_extracted"] == 3
    assert (data_dir / "g1" / "zip_contacts.csv").is_file()
    assert (data_dir / "seven_contacts.csv").is_file()
    assert (data_dir / "folder" / "t_contacts.tsv").is_file()

    dbsearch.rebuild(full=True)
    assert dbsearch.search_phone("09121112233")
    assert dbsearch.search_phone("09124445566")
    assert dbsearch.search_phone("09127778899")


def test_tar_zst_supported(tmp_path):
    bot_dir = tmp_path / "bot"
    bot_dir.mkdir()
    inner = tmp_path / "members"
    inner.mkdir()
    (inner / "z_contacts.csv").write_text("phone,name\n09128881122,زیستد\n", encoding="utf-8")
    tar_bytes = io.BytesIO()
    with tarfile.open(fileobj=tar_bytes, mode="w") as tf:
        tf.add(inner / "z_contacts.csv", arcname="sub/z_contacts.csv")
    (bot_dir / "arch.tar.zst").write_bytes(zstd.ZstdCompressor().compress(tar_bytes.getvalue()))

    s = extract_data.extract_all(bot_dir)
    assert s["extracted"] == 1 and s["files_extracted"] == 1
    assert (bot_dir / "sub" / "z_contacts.csv").read_text(encoding="utf-8").find("09128881122") != -1


def test_single_compressed_gz_bz2_xz_zst(tmp_path):
    bot_dir = tmp_path / "bot"
    bot_dir.mkdir()
    (bot_dir / "a.csv.gz").write_bytes(__import__("gzip").compress(b"phone\n09120000001\n"))
    (bot_dir / "b.csv.bz2").write_bytes(__import__("bz2").compress(b"phone\n09120000002\n"))
    (bot_dir / "c.csv.xz").write_bytes(__import__("lzma").compress(b"phone\n09120000003\n"))
    (bot_dir / "d.csv.zst").write_bytes(zstd.ZstdCompressor().compress(b"phone\n09120000004\n"))
    s = extract_data.extract_all(bot_dir)
    assert s["extracted"] == 4 and s["failed"] == 0 and s["files_extracted"] == 4
    for fname, phone in (("a.csv", "09120000001"), ("b.csv", "09120000002"), ("c.csv", "09120000003"), ("d.csv", "09120000004")):
        p = bot_dir / fname
        assert p.is_file() and phone in p.read_text()


def test_zip_aes_passwords_and_unencrypted(tmp_path, isolated_cfg):
    data_dir = isolated_cfg.db_dir_path()
    zpath = data_dir / "encrypted.zip"
    with pyzipper.AESZipFile(str(zpath), "w", compression=pyzipper.ZIP_DEFLATED, encryption=pyzipper.WZ_AES) as zf:
        zf.setpassword(b"secret42")
        zf.writestr("safe/aes.csv", "phone,name\n09123334455,رمزدار\n")

    # Only wrong password -> clean failure status, nothing written, bot keeps going.
    s_bad = extract_data.extract_all(passwords=["nope1", "nope2"])
    assert s_bad["extracted"] == 0 and s_bad["failed"] == 1
    assert s_bad["results"][0]["status"] == "wrong_password"
    assert not list(data_dir.glob("**/aes.csv"))

    # Multiple candidate passwords -> correct one picked automatically.
    s_ok = extract_data.extract_all(passwords=["still_wrong", "secret42"])
    assert s_ok["extracted"] == 1 and s_ok["files_extracted"] == 1 and s_ok["failed"] == 0
    assert (data_dir / "safe" / "aes.csv").is_file()
    # Temporary staging directory must be cleaned afterwards.
    tmp_stage = data_dir / extract_data.TMP_DIR_NAME
    assert not tmp_stage.exists() or not any(tmp_stage.iterdir())

    # Unencrypted zip still works even when passwords are configured.
    _make_zip(data_dir / "plain.zip", {"plain.csv": "phone\n09123434456\n"})
    s_plain = extract_data.extract_all(passwords=["secret42"])
    assert s_plain["extracted"] == 1 and (data_dir / "plain.csv").is_file()


def test_7z_password_protected(tmp_path):
    bot_dir = tmp_path / "bot"
    bot_dir.mkdir()
    _make_7z(
        bot_dir / "locked.7z",
        {"sec7.csv": "phone,name\n09126660000,هفت\n"},
        tmp_path / "build7",
        password="seven77",
    )
    s_missing = extract_data.extract_all(bot_dir, passwords=["wrong"])
    assert s_missing["extracted"] == 0 and s_missing["failed"] == 1
    assert not (bot_dir / "sec7.csv").exists()

    s_ok = extract_data.extract_all(bot_dir, passwords=["seven77"])
    assert s_ok["extracted"] == 1 and s_ok["files_extracted"] == 1
    assert (bot_dir / "sec7.csv").is_file()


def test_zip_slip_symlink_and_env_protection(tmp_path):
    bot_dir = tmp_path / "bot"
    bot_dir.mkdir()
    env_file = bot_dir / ".env"
    env_file.write_text("BOT_TOKEN=keep_this_secret\n", encoding="utf-8")

    evil_zip = bot_dir / "evil.zip"
    with zipfile.ZipFile(evil_zip, "w") as zf:
        zf.writestr("../../escaped_outside.txt", "should not escape")
        zf.writestr("sub/../../also_outside.txt", "no")
        zf.writestr(".env", "BOT_TOKEN=hijacked")
        zf.writestr(".extract_state.json", "{}")
        zf.writestr("good/ok.csv", "phone\n09129998877\n")
        # Symlink entry in zip pointing outside.
        zi = zipfile.ZipInfo("link.csv")
        zi.external_attr = (stat.S_IFLNK | 0o777) << 16
        zf.writestr(zi, "../../.env")

    # Tar with symlink pointing outside the bot folder too.
    tar_bytes_path = bot_dir / "links.tar"
    with tarfile.open(tar_bytes_path, "w") as tf:
        ti = tarfile.TarInfo("symlink_dir")
        ti.type = tarfile.SYMTYPE
        ti.linkname = "../.."
        tf.addfile(ti)
        data = b"phone\n09121110000\n"
        ti2 = tarfile.TarInfo("normal.csv")
        ti2.size = len(data)
        tf.addfile(ti2, io.BytesIO(data))

    s = extract_data.extract_all(bot_dir)
    assert s["extracted"] == 2
    assert not (tmp_path / "escaped_outside.txt").exists()
    assert not (bot_dir.parent / "also_outside.txt").exists()
    assert env_file.read_text(encoding="utf-8") == "BOT_TOKEN=keep_this_secret\n"
    assert (bot_dir / "good" / "ok.csv").is_file()
    assert (bot_dir / "normal.csv").is_file()
    # Never restore symlinks from archives, and never symlink target dir named symlink_dir.
    assert not (bot_dir / "symlink_dir").exists()
    assert not any(p.is_symlink() for p in bot_dir.rglob("*"))


def test_state_skip_force_and_changed_archive(tmp_path):
    bot_dir = tmp_path / "bot"
    bot_dir.mkdir()
    z = _make_zip(bot_dir / "a.zip", {"one.csv": "phone\n09120001111\n"})

    s1 = extract_data.extract_all(bot_dir)
    assert s1["extracted"] == 1 and s1["skipped"] == 0

    s2 = extract_data.extract_all(bot_dir)
    assert s2["extracted"] == 0 and s2["skipped"] == 1

    # Delete extracted file, without force it stays skipped because archive unchanged.
    (bot_dir / "one.csv").unlink()
    s2b = extract_data.extract_all(bot_dir)
    assert s2b["skipped"] == 1 and not (bot_dir / "one.csv").exists()

    # force=True re-extracts.
    s3 = extract_data.extract_all(bot_dir, force=True)
    assert s3["extracted"] == 1 and (bot_dir / "one.csv").is_file()

    # Changing the archive on disk triggers automatic extraction again.
    import time

    time.sleep(0.01)
    with zipfile.ZipFile(z, "w") as zf:
        zf.writestr("two.csv", "phone\n09120002222\n")
    os.utime(z, (time.time() + 5, time.time() + 5))
    s4 = extract_data.extract_all(bot_dir)
    assert s4["extracted"] == 1 and (bot_dir / "two.csv").is_file()


def test_corrupted_archive_does_not_break_others(tmp_path):
    bot_dir = tmp_path / "bot"
    bot_dir.mkdir()
    (bot_dir / "broken.zip").write_bytes(b"this is not a real zip archive")
    _make_zip(bot_dir / "ok.zip", {"ok.csv": "phone\n09123456780\n"})
    s = extract_data.extract_all(bot_dir)
    assert s["failed"] == 1 and s["extracted"] == 1
    assert (bot_dir / "ok.csv").is_file()


def test_config_archive_settings_from_env(monkeypatch):
    monkeypatch.delenv("ARCHIVE_PASSWORD", raising=False)
    monkeypatch.delenv("ARCHIVE_PASSWORDS", raising=False)
    monkeypatch.delenv("AUTO_EXTRACT", raising=False)
    c = config_module.Config.from_env(load_env=False)
    assert c.auto_extract is True and c.archive_passwords == []

    monkeypatch.setenv("ARCHIVE_PASSWORD", "pass,with,comma")
    monkeypatch.setenv("ARCHIVE_PASSWORDS", "p2, p3 ; p4")
    monkeypatch.setenv("AUTO_EXTRACT", "false")
    c2 = config_module.Config.from_env(load_env=False)
    assert c2.auto_extract is False
    assert c2.archive_passwords == ["pass,with,comma", "p2", "p3", "p4"]


def test_bot_auto_extract_on_rebuild_and_startup_helper(isolated_cfg, make_msg):
    data_dir = isolated_cfg.db_dir_path()
    _make_zip(data_dir / "b1.zip", {"fromb1.csv": "phone,name\n09125556677,اولین\n"})
    ex = bot._run_auto_extract()
    assert ex is not None and ex["extracted"] == 1 and (data_dir / "fromb1.csv").is_file()

    _make_zip(data_dir / "b2.zip", {"fromb2.csv": "phone,name\n09126667788,دومین\n"})
    m = make_msg("/rebuild", user_id=9001)
    asyncio.run(bot.cmd_rebuild(m, None))
    assert (data_dir / "fromb2.csv").is_file()
    assert any("انجام شد" in e for e in m.edited)


def test_web_upload_zip_auto_extracts_and_indexes(isolated_cfg):
    async def scenario():
        app = webapp.create_app(token=WEB_PASS)
        async with TestClient(TestServer(app)) as client:
            csrf = await _login(client)
            data_dir = isolated_cfg.db_dir_path()
            zip_path = data_dir.parent / "payload_source.zip"
            _make_zip(zip_path, {"web_extracted.csv": "phone,name\n09127776655,وب‌زیم\n"})

            fd = FormData()
            fd.add_field("csrf", value=csrf)
            fd.add_field("auto_rebuild", value="1")
            fd.add_field(
                "files",
                value=zip_path.read_bytes(),
                filename="payload_from_web.zip",
                content_type="application/zip",
            )
            r = await client.post("/upload", data=fd, allow_redirects=False)
            assert r.status == 303
            await _wait_rebuild_done(client)
            assert (data_dir / "web_extracted.csv").is_file()
            assert dbsearch.search_phone("09127776655")

    asyncio.run(scenario())


# --- RAR logic unit tests via mock (independent of unrar binary presence) ---

class _FakeInfo:
    def __init__(self, name: str, data: bytes = b"", is_dir: bool = False, is_link: bool = False):
        self.filename = name
        self.file_size = len(data)
        self._is_dir = is_dir
        self._is_link = is_link
        self._data = data

    def isdir(self) -> bool:
        return self._is_dir

    def is_symlink(self) -> bool:
        return self._is_link


def test_rar_password_retry_symlink_skip_and_chain(tmp_path, monkeypatch):
    bot_dir = tmp_path / "bot"
    bot_dir.mkdir()
    rar_a = bot_dir / "part1_set.part1.rar"
    rar_a.write_bytes(b"fake rar header for mock")

    real_cfg = config_module.get_config()

    class FakeRar:
        infos = [
            _FakeInfo("evil_symlink", b"ignore", is_link=True),
            _FakeInfo("../outside.csv", b"escape"),
            _FakeInfo("db/members.csv", "phone,name\n09123434567,رار موک\n".encode("utf-8")),
        ]
        good_pw = "rarpass9"

        def __init__(self, path):
            self.path = path
            self.pw = None

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def setpassword(self, pw):
            self.pw = pw

        def infolist(self):
            return list(self.infos)

        def open(self, info):
            if self.pw != self.good_pw:
                # Real rarfile raises PasswordRequired or BadRarFile on bad key.
                raise rarfile.PasswordRequired("password needed")
            return io.BytesIO(info._data)

    monkeypatch.setattr(extract_data.rarfile, "RarFile", FakeRar)

    # Without right password -> clean failure status, no files in bot/.
    s1 = extract_data.extract_all(bot_dir, passwords=["wrong1"])
    assert s1["failed"] == 1 and s1["extracted"] == 0
    assert not (tmp_path / "outside.csv").exists()

    # With correct password -> only real non-symlink file in bot/ folder.
    s2 = extract_data.extract_all(bot_dir, passwords=["wrong1", FakeRar.good_pw])
    assert s2["extracted"] == 1 and s2["files_extracted"] == 1
    assert (bot_dir / "db" / "members.csv").is_file()
    assert not (tmp_path / "outside.csv").exists()
    assert not (bot_dir / "evil_symlink").exists()
    assert real_cfg is config_module.get_config()


def test_rar_missing_tools_status_and_tar_zst_single(tmp_path, monkeypatch):
    bot_dir = tmp_path / "bot"
    bot_dir.mkdir()
    p = bot_dir / "sample.rar"
    p.write_bytes(b"Rar!\x1a\x07\x00")

    monkeypatch.setattr(extract_data, "_extract_rar", lambda *a, **k: "tool_missing")
    s = extract_data.extract_all(bot_dir)
    assert s["failed"] == 1
    assert s["results"][0]["status"] == "tool_missing"
    assert "unrar" in s["results"][0]["message"]


def test_install_sh_syntax_and_gitignore_archive_protection():
    import subprocess

    repo_root = Path(__file__).resolve().parent.parent
    script = repo_root / "install.sh"
    assert script.is_file()
    subprocess.run(["bash", "-n", str(script)], check=True, capture_output=True)

    gi = (repo_root / ".gitignore").read_text(encoding="utf-8")
    for pat in ("*.zip", "*.rar", "*.7z", ".env", "data/*"):
        assert pat in gi.splitlines()
