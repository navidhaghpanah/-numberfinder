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
    for name in ("install.sh", "extract_data.py", ".env.example"):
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


def _write_fake_python3(fake_bin: Path, blocked_venv_dir: str | None) -> None:
    """Put a python3 wrapper in fake_bin that handles venvs offline and no-ops pip."""
    real_py = sys.executable  # Keep venv interpreter (has py7zr, pyzipper, etc.)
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
    if BLOCKED and target == BLOCKED:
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

    # Stub unrar and sudo so tests never download tools or touch root/network.
    fake_unrar = fake_bin / "unrar"
    fake_unrar.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_unrar.chmod(0o755)
    fake_sudo = fake_bin / "sudo"
    fake_sudo.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    fake_sudo.chmod(0o755)


def _write_offline_repo_tarball(tmp_path: Path, bot_py_text: str | None = None) -> Path:
    import shutil

    src_root = tmp_path / "tar_src" / "numberfinder-test"
    src_root.mkdir(parents=True)
    for py_file in REPO_ROOT.glob("*.py"):
        shutil.copy2(py_file, src_root / py_file.name)
    if bot_py_text is not None:
        (src_root / "bot.py").write_text(bot_py_text, encoding="utf-8")
    shutil.copy2(REPO_ROOT / ".env.example", src_root / ".env.example")
    (src_root / "requirements.txt").write_text("", encoding="utf-8")
    tarball = tmp_path / "repo_offline.tar.gz"
    with tarfile.open(tarball, "w:gz") as tf:
        tf.add(src_root, arcname="numberfinder-test")
    return tarball


def test_install_sh_interactive_prompts_collect_inputs_and_autostart(tmp_path: Path) -> None:
    """Drive install.sh through a real pseudo-terminal (PTY) / controlling TTY.

    Verifies that during installation the script asks for:
      1) BOT_TOKEN (retries invalid input; strips BOT_TOKEN= and quotes),
      2) ADMIN_IDS,
      3) ALLOWED_USER_IDS (defaults to admin IDs for privacy on Enter),
      4) Archive passwords (several comma-separated ones),
    then extracts password-protected archives with that password into DATA_DIR
    and automatically starts the bot without manual .env editing.
    """
    import errno
    import fcntl
    import pty
    import select
    import termios
    import time

    from dotenv import dotenv_values
    import pyzipper

    data_dir = tmp_path / "aws-bot"
    data_dir.mkdir()

    # Normal zip (unencrypted) + AES zip protected by password 'ZipSecret77'.
    with zipfile.ZipFile(data_dir / "plain.zip", "w") as zf:
        zf.writestr("p1.csv", "phone,name\n09121000001,PlainOne\n")
    with pyzipper.AESZipFile(
        str(data_dir / "secret.zip"), "w", compression=pyzipper.ZIP_DEFLATED, encryption=pyzipper.WZ_AES
    ) as zf:
        zf.setpassword(b"ZipSecret77")
        zf.writestr("p2.csv", "phone,name\n09121000002,SecretTwo\n")

    tarball = _write_offline_repo_tarball(tmp_path, bot_py_text='print("BOT_STARTED_AUTOMATICALLY_OK", flush=True)\n')
    fake_bin = tmp_path / "fakebin"
    fake_bin.mkdir()
    _write_fake_python3(fake_bin, None)

    fake_home = tmp_path / "home"
    fake_home.mkdir()
    env = os.environ.copy()
    for k in ("BOT_TOKEN", "ADMIN_IDS", "ALLOWED_USER_IDS", "ARCHIVE_PASSWORD", "ARCHIVE_PASSWORDS", "BOT_DIR", "CODE_DIR_OVERRIDE"):
        env.pop(k, None)
    env.update(
        {
            "HOME": str(fake_home),
            "PATH": f"{fake_bin}:/usr/bin:/bin",
            "REPO_TARBALL": str(tarball),
        }
    )

    master_fd, slave_fd = pty.openpty()

    def _make_ctty() -> None:
        os.setsid()
        fcntl.ioctl(0, termios.TIOCSCTTY, 0)

    script_path = str(REPO_ROOT / "install.sh")
    proc = subprocess.Popen(
        ["bash", script_path, "--dir", str(data_dir)],
        stdin=slave_fd,
        stdout=slave_fd,
        stderr=slave_fd,
        cwd=str(data_dir),
        env=env,
        close_fds=True,
        preexec_fn=_make_ctty,
    )
    os.close(slave_fd)

    dummy_tok = "123456789:dummy_test_token_not_a_secret"
    steps = [
        ("BOT_TOKEN: ", "not-a-valid-token"),
        ("BOT_TOKEN: ", f"  BOT_TOKEN='{dummy_tok}'  "),
        ("2) Your numeric Telegram ID", "My telegram id is 555777888 thanks"),
        ("3) Who is allowed to search", ""),  # Press Enter -> only ADMIN_IDS
        ("4) Archive passwords", "WrongPw1,ZipSecret77"),
    ]

    transcript_parts: list[str] = []
    cursor = 0
    deadline = time.monotonic() + 45.0
    try:
        for marker, answer in steps:
            while True:
                full = "".join(transcript_parts)
                idx = full.find(marker, cursor)
                if idx >= 0:
                    cursor = idx + len(marker)
                    break
                remaining = deadline - time.monotonic()
                assert remaining > 0, f"Timed out waiting for prompt {marker!r}.\nSo far:\n{full}"
                r, _, _ = select.select([master_fd], [], [], min(1.0, remaining))
                if not r:
                    continue
                try:
                    chunk = os.read(master_fd, 4096)
                except OSError as exc:
                    if exc.errno == errno.EIO:
                        chunk = b""
                    else:
                        raise
                assert chunk, f"Child ended before prompt {marker!r}.\nTranscript:\n{''.join(transcript_parts)}"
                transcript_parts.append(chunk.decode("utf-8", errors="replace"))
            # Small pause so read/read -s has started (echo disabled before sending).
            time.sleep(0.2)
            os.write(master_fd, answer.encode("utf-8") + b"\r")

        # Drain until EOF / child exit.
        while True:
            remaining = deadline - time.monotonic()
            assert remaining > 0, f"Timed out waiting for install.sh to finish.\n{''.join(transcript_parts)}"
            r, _, _ = select.select([master_fd], [], [], min(1.0, remaining))
            if r:
                try:
                    chunk = os.read(master_fd, 4096)
                    if not chunk:
                        break
                    transcript_parts.append(chunk.decode("utf-8", errors="replace"))
                except OSError as exc:
                    if exc.errno == errno.EIO:
                        break
                    raise
            elif proc.poll() is not None:
                break
        proc.wait(timeout=15)
    finally:
        try:
            os.close(master_fd)
        except OSError:
            pass
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=10)

    transcript = "".join(transcript_parts)
    assert proc.returncode == 0, f"install.sh failed (rc={proc.returncode}):\n{transcript}"
    _assert_english(transcript, "interactive install.sh transcript")

    assert "WARN: This does not look like a BotFather token" in transcript
    assert "BOT_STARTED_AUTOMATICALLY_OK" in transcript
    # Secret token value itself should never be echoed on the terminal.
    assert dummy_tok not in transcript

    code_dir = data_dir / ".numberfinder"
    env_vals = dotenv_values(str(code_dir / ".env"))
    assert env_vals.get("BOT_TOKEN") == dummy_tok
    assert env_vals.get("ADMIN_IDS") == "555777888"
    assert env_vals.get("ALLOWED_USER_IDS") == "555777888"
    assert env_vals.get("ARCHIVE_PASSWORDS") == "WrongPw1,ZipSecret77"
    assert env_vals.get("DB_DIR") == str(data_dir.resolve())

    # Archive password given at install time was used in the same install run.
    assert (data_dir / "p1.csv").is_file()
    assert (data_dir / "p2.csv").read_text(encoding="utf-8").strip().endswith("09121000002,SecretTwo")
    assert (code_dir / "localindex.db").is_file()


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
