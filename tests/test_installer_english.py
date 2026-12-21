"""Tests for English-only terminal logs and install.sh fallback on restricted mounts."""

from __future__ import annotations

import os
import re
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path

import py7zr

import extract_data

REPO_ROOT = Path(__file__).resolve().parent.parent

PERSIAN_RE = re.compile(r"[\u0600-\u06FF\uFB50-\uFDFF\uFE70-\uFEFF]")


def _assert_english(text: str, context: str) -> None:
    found = PERSIAN_RE.findall(text)
    assert not found, f"Non-English script found in {context}: {found[:10]!r}"


def test_install_sh_and_extract_data_contain_no_persian_script() -> None:
    for name in ("install.sh", "extract_data.py"):
        raw = (REPO_ROOT / name).read_text(encoding="utf-8")
        assert raw.isascii(), f"{name} should be plain ASCII so terminals never mangle LTR logs"
        assert "format_summary_fa" not in raw

    help_res = subprocess.run(
        ["bash", str(REPO_ROOT / "install.sh"), "--help"],
        capture_output=True,
        text=True,
        check=True,
    )
    _assert_english(help_res.stdout + help_res.stderr, "install.sh --help")


def test_install_sh_syntax() -> None:
    subprocess.run(["bash", "-n", str(REPO_ROOT / "install.sh")], check=True)


def test_install_sh_falls_back_when_data_folder_venv_fails(tmp_path: Path) -> None:
    """Simulate EPERM ('Operation not permitted') on .venv/bin/python inside DATA_DIR.

    Reproduces the VPS case where `python3 -m venv` succeeds in the data folder
    (or leaves a broken .venv behind) but running that .venv/bin/python is blocked.
    The installer must not crash, must clean its broken .venv out of the data folder,
    must install/run the app from another directory and keep DB_DIR + extracted
    files inside the user's data folder, with all logs in English.
    """
    fake_bin = tmp_path / "fakebin"
    fake_bin.mkdir()

    real_py = sys.executable  # Keep venv interpreter (has py7zr, pyzipper, etc.)
    blocked_venv_dir = str((tmp_path / "aws-bot" / ".numberfinder" / ".venv").resolve())

    wrapper_src = f'''#!{real_py}
import os, shutil, sys

REAL = {real_py!r}
BLOCKED = {blocked_venv_dir!r}

def write_bin_script(path, body):
    if os.path.lexists(path):
        os.remove(path)
    with open(path, "w") as fh:
        fh.write(body)
    os.chmod(path, 0o755)

args = sys.argv[1:]
if len(args) >= 2 and args[0] == "-m" and args[1] == "venv":
    target = os.path.realpath(args[-1])
    shutil.rmtree(target, ignore_errors=True)
    os.makedirs(target, exist_ok=True)
    binpy = os.path.join(target, "bin", "python")
    if target == BLOCKED:
        # Simulate `python3 -m venv` succeeding while running .venv/bin/python fails (EPERM).
        write_bin_script(binpy, '#!/bin/sh\\necho "Operation not permitted" >&2\\nexit 1\\n')
        sys.exit(0)
    os.system(f'{{REAL!r}} -m venv --without-pip ' + repr(target) + " >/dev/null 2>&1")
    write_bin_script(
        binpy,
        '#!/bin/sh\\nif [ "$1" = "-m" ] && [ "$2" = "pip" ]; then exit 0; fi\\n'
        + f'exec {{REAL!r}} "$@"\\n',
    )
    sys.exit(0)

os.execv(REAL, [REAL] + args)
'''
    wrapper = fake_bin / "python3"
    wrapper.write_text(wrapper_src, encoding="utf-8")
    wrapper.chmod(0o755)

    # Stub unrar in PATH so the test never downloads portable tools over the network.
    fake_unrar = fake_bin / "unrar"
    fake_unrar.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_unrar.chmod(0o755)
    fake_sudo = fake_bin / "sudo"
    fake_sudo.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    fake_sudo.chmod(0o755)

    data_dir = tmp_path / "aws-bot"
    data_dir.mkdir()
    # Broken .venv left over from a previous failed run on the data folder.
    leftover_venv = data_dir / ".numberfinder" / ".venv" / "bin"
    leftover_venv.mkdir(parents=True)
    (leftover_venv / "python").write_text("not executable", encoding="utf-8")

    # Archives placed in the user's folder (DATA_DIR).
    with zipfile.ZipFile(data_dir / "contacts.zip", "w") as zf:
        zf.writestr("inner/from_zip.csv", "phone,name\n09120001111,FromZip\n")
    src_7z = tmp_path / "make7z.csv"
    src_7z.write_text("phone,name\n09120002222,FromSeven\n", encoding="utf-8")
    with py7zr.SevenZipFile(str(data_dir / "contacts.7z"), "w") as z:
        z.write(src_7z, arcname="from_seven.csv")

    # Local repo tarball with real extract_data.py/config.py/dbsearch.py (no network download).
    import shutil

    src_root = tmp_path / "tar_src" / "numberfinder-test"
    src_root.mkdir(parents=True)
    for py_file in REPO_ROOT.glob("*.py"):
        shutil.copy2(py_file, src_root / py_file.name)
    shutil.copy2(REPO_ROOT / ".env.example", src_root / ".env.example")
    (src_root / "requirements.txt").write_text("", encoding="utf-8")
    tarball = tmp_path / "repo.tar.gz"
    with tarfile.open(tarball, "w:gz") as tf:
        tf.add(src_root, arcname="numberfinder-test")

    fake_home = tmp_path / "home"
    fake_home.mkdir()
    env = os.environ.copy()
    env.pop("BOT_DIR", None)
    env.pop("CODE_DIR_OVERRIDE", None)
    env.update(
        {
            "HOME": str(fake_home),
            "PATH": f"{fake_bin}:/usr/bin:/bin",
            "REPO_TARBALL": str(tarball),
            "START_BOT": "0",
            "PYTHONPATH": str(REPO_ROOT),
        }
    )

    res = subprocess.run(
        ["bash", str(REPO_ROOT / "install.sh"), "--dir", str(data_dir)],
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
    )
    out = res.stdout + "\n" + res.stderr
    _assert_english(out, "install.sh run output")
    assert res.returncode == 0, f"install.sh failed ({res.returncode}):\n{out}"
    assert "Traceback" not in out

    # Broken venv inside data folder was cleaned out, and data folder has extracted data.
    assert not (data_dir / ".numberfinder" / ".venv").exists()
    assert (data_dir / "inner" / "from_zip.csv").is_file()
    assert (data_dir / "from_seven.csv").is_file()

    # Program and index were placed under $HOME/.local/share/numberfinder (off data dir).
    code_dir = fake_home / ".local" / "share" / "numberfinder"
    assert (code_dir / ".venv").is_dir()
    assert (code_dir / "run_bot.sh").is_file()
    assert (code_dir / "localindex.db").is_file()
    assert not (data_dir / "localindex.db").exists()

    env_text = (code_dir / ".env").read_text(encoding="utf-8")
    assert f"DB_DIR={data_dir.resolve()}" in env_text


def test_extract_results_and_summary_are_english(tmp_path: Path) -> None:
    data_dir = tmp_path / "bot"
    data_dir.mkdir()

    # Encrypted AES zip with no password given -> password_required status.
    import pyzipper

    with pyzipper.AESZipFile(
        str(data_dir / "locked.zip"), "w", compression=pyzipper.ZIP_DEFLATED, encryption=pyzipper.WZ_AES
    ) as zf:
        zf.setpassword(b"topsecret")
        zf.writestr("a.csv", "phone\n09120003333\n")

    # Corrupt zip file -> error status (never crashes batch).
    (data_dir / "broken.zip").write_bytes(b"this is not really a zip")

    progress_msgs: list[str] = []
    summary = extract_data.extract_all(data_dir, passwords=[], progress=progress_msgs.append)
    assert summary["archives_found"] == 2
    assert summary["extracted"] == 0
    assert summary["failed"] == 2

    msgs = list(progress_msgs) + [format_msg for format_msg in extract_data.format_summary(summary).splitlines()]
    msgs += [str(r["message"]) for r in summary["results"]]
    for m in msgs:
        _assert_english(m, "extract_data message")
