"""Regression tests for install.sh never freezing mid-install on slow/noexec/broken VPS setups."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import textwrap
import zipfile
from pathlib import Path

from tests.test_installer_english import (
    REPO_ROOT,
    _assert_english,
    _write_offline_repo_tarball,
)

BASE_ENV_KEYS = (
    "BOT_TOKEN",
    "ADMIN_IDS",
    "ALLOWED_USER_IDS",
    "ARCHIVE_PASSWORD",
    "ARCHIVE_PASSWORDS",
    "BOT_DIR",
    "CODE_DIR_OVERRIDE",
)


def _base_env(fake_bin: Path, tarball: Path, home: Path) -> dict[str, str]:
    env = os.environ.copy()
    for k in BASE_ENV_KEYS:
        env.pop(k, None)
    env.pop("NF_VENV_TIMEOUT_SECS", None)
    env.update(
        {
            "HOME": str(home),
            "PATH": f"{fake_bin}:/usr/bin:/bin",
            "REPO_TARBALL": str(tarball),
            "START_BOT": "0",
            "PYTHONPATH": str(REPO_ROOT),
        }
    )
    return env


def _write_simple_stubs(fake_bin: Path, sudo_ok_for_true: bool = False) -> None:
    fake_bin.mkdir(parents=True, exist_ok=True)
    unrar = fake_bin / "unrar"
    unrar.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    unrar.chmod(0o755)

    sudo = fake_bin / "sudo"
    if sudo_ok_for_true:
        sudo.write_text(
            textwrap.dedent(
                """\
                #!/bin/sh
                if [ "${1:-}" = "-n" ] && [ "${2:-}" = "true" ]; then exit 0; fi
                if [ "${1:-}" = "-n" ]; then shift; fi
                if [ "${1:-}" = "env" ]; then
                  shift
                  while [ $# -gt 0 ] && echo "$1" | grep -q "="; do shift; done
                fi
                if [ "${1:-}" = "apt-get" ]; then exec "$@"; fi
                exit 1
                """
            ),
            encoding="utf-8",
        )
    else:
        sudo.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    sudo.chmod(0o755)


def _cleanup_shared_fallbacks() -> None:
    for d in (Path(f"/var/tmp/numberfinder-{os.getuid()}"), Path(f"/tmp/numberfinder-{os.getuid()}")):
        if d.exists():
            shutil.rmtree(d, ignore_errors=True)


def _shim_bin_python(venv_dir: str, mode: str = "pip_ok") -> str:
    """Shell body for a fake venv bin/python. __REAL__ is replaced with the test interpreter."""
    lines = ["#!/bin/sh"]
    if mode == "pip_ok":
        lines.append('if [ "$1" = "-m" ] && [ "$2" = "pip" ]; then exit 0; fi')
    elif mode == "getpip_needed":
        lines.extend(
            [
                f'venv_dir="{venv_dir}"',
                'if [ "$1" = "-m" ] && [ "$2" = "ensurepip" ]; then echo "No module named ensurepip" >&2; exit 1; fi',
                'if [ "$1" = "-m" ] && [ "$2" = "pip" ]; then',
                '  if [ -f "$venv_dir/.pip_bootstrapped" ]; then exit 0; fi',
                '  echo "No module named pip" >&2',
                "  exit 1",
                "fi",
                'case "$1" in',
                "  */get-pip.py)",
                '    touch "$venv_dir/.pip_bootstrapped"',
                '    echo "GETPIP_BOOTSTRAP_EXECUTED"',
                "    exit 0 ;;",
                "esac",
            ]
        )
    lines.append('exec "__REAL__" "$@"')
    return "\n".join(lines) + "\n"


def _write_python_wrapper(fake_bin: Path, py_src: str) -> None:
    src = textwrap.dedent(py_src).replace("__REAL__", sys.executable).replace("__BASE__", sys._base_executable)
    wrapper = fake_bin / "python3"
    wrapper.write_text(f"#!{sys.executable}\n" + src.lstrip(), encoding="utf-8")
    wrapper.chmod(0o755)


def test_installer_does_not_freeze_when_venv_and_broken_python_hang(tmp_path: Path) -> None:
    """Reproduce the screenshot: apt fails, .venv left broken, .venv/python and venv hang forever."""
    data_dir = tmp_path / "aws-bot"
    data_dir.mkdir()
    leftover_bin = data_dir / ".numberfinder" / ".venv" / "bin"
    leftover_bin.mkdir(parents=True)
    leftover_py = leftover_bin / "python"
    leftover_py.write_text("#!/bin/sh\ntrap '' TERM\nwhile true; do sleep 30; done\n", encoding="utf-8")
    leftover_py.chmod(0o755)

    with zipfile.ZipFile(data_dir / "records.zip", "w") as zf:
        zf.writestr("rec.csv", "phone,name\n09121112233,AfterFreezeFix\n")

    tarball = _write_offline_repo_tarball(tmp_path, bot_py_text='print("BOT_OK_NO_FREEZE", flush=True)\n')
    fake_bin = tmp_path / "fakebin"
    _write_simple_stubs(fake_bin, sudo_ok_for_true=True)

    calls_log = tmp_path / "calls.log"
    fake_apt = fake_bin / "apt-get"
    fake_apt.write_text(
        f'#!/bin/sh\necho "APT:$*" >> "{calls_log}"\nexit 1\n',
        encoding="utf-8",
    )
    fake_apt.chmod(0o755)

    py_src = """
        import os, subprocess, sys

        args = sys.argv[1:]
        if len(args) >= 2 and args[0] == "-m" and args[1] == "venv":
            target = os.path.realpath(args[-1])
            with open("__CALLS__", "a") as fh:
                fh.write("VENV:" + target + "\\n")
            if target.startswith("__DATA__" + os.sep):
                subprocess.call(["sh", "-c", "trap '' TERM; while true; do sleep 30; done"])
                sys.exit(1)
            subprocess.run(["__BASE__", "-m", "venv", "--without-pip", target], check=True)
            binpy = os.path.join(target, "bin", "python")
            if os.path.lexists(binpy):
                os.remove(binpy)
            with open(binpy, "w") as fh:
                fh.write(__SHIM__)
            os.chmod(binpy, 0o755)
            sys.exit(0)

        os.execv("__REAL__", ["__REAL__"] + args)
    """.replace("__CALLS__", str(calls_log)).replace("__DATA__", str(data_dir)).replace(
        "__SHIM__", repr(_shim_bin_python("", "pip_ok"))
    )
    _write_python_wrapper(fake_bin, py_src)

    home = tmp_path / "home"
    home.mkdir()
    env = _base_env(fake_bin, tarball, home)
    env["NF_VENV_TIMEOUT_SECS"] = "2"

    try:
        res = subprocess.run(
            ["bash", str(REPO_ROOT / "install.sh"), "--dir", str(data_dir), "--non-interactive"],
            capture_output=True,
            text=True,
            env=env,
            timeout=45,
        )
    finally:
        subprocess.run(["pkill", "-9", "-f", "sleep 30"], check=False)
        _cleanup_shared_fallbacks()

    out = res.stdout + "\n" + res.stderr
    _assert_english(out, "installer freeze-fallback output")
    assert res.returncode == 0, f"Installer failed under simulated VPS freeze conditions:\n{out}"
    assert "WARN: apt-get update did not succeed" in out
    # Remaining optional apt installs must be skipped once apt-get update fails.
    log_text = calls_log.read_text(encoding="utf-8").splitlines()
    apt_lines = [ln for ln in log_text if ln.startswith("APT:")]
    assert len(apt_lines) == 1, f"Expected only one apt attempt after update failure, got {apt_lines}"

    code_dir = home / ".local" / "share" / "numberfinder"
    assert (code_dir / ".venv" / "bin" / "python").exists()
    assert (code_dir / "bot.py").is_file()
    assert not (data_dir / ".numberfinder" / ".venv").exists()
    assert (data_dir / "rec.csv").read_text(encoding="utf-8").strip().endswith("09121112233,AfterFreezeFix")
    env_text = (code_dir / ".env").read_text(encoding="utf-8")
    assert f"DB_DIR={data_dir.resolve()}" in env_text


def test_installer_skips_noexec_data_dir_without_touching_venv(tmp_path: Path) -> None:
    """When /proc/self/mountinfo reports noexec, never run python -m venv inside that mount."""
    noexec_root = tmp_path / "noexec_data"
    data_dir = noexec_root / "aws-bot"
    data_dir.mkdir(parents=True)
    home = tmp_path / "exec_home"
    home.mkdir()
    with zipfile.ZipFile(data_dir / "c.zip", "w") as zf:
        zf.writestr("c.csv", "phone\n09121119999\n")

    tarball = _write_offline_repo_tarball(tmp_path)
    fake_bin = tmp_path / "fakebin"
    _write_simple_stubs(fake_bin)
    venv_calls = tmp_path / "venv_calls.txt"

    py_src = """
        import os, sys

        NOEXEC_ROOT = "__NOEXEC__"
        VENV_LOG = "__VENV_LOG__"
        REAL = "__REAL__"
        args = sys.argv[1:]

        if args and args[0] == "-":
            body = sys.stdin.read()
            if "/proc/self/mountinfo" in body:
                target = os.path.realpath(args[1])
                if target == NOEXEC_ROOT or target.startswith(NOEXEC_ROOT + os.sep):
                    sys.exit(0)
                sys.exit(1)

        if len(args) >= 2 and args[0] == "-m" and args[1] == "venv":
            target = os.path.realpath(args[-1])
            with open(VENV_LOG, "a") as fh:
                fh.write(target + "\\n")
            import shutil
            shutil.rmtree(target, ignore_errors=True)
            os.makedirs(os.path.join(target, "bin"), exist_ok=True)
            binpy = os.path.join(target, "bin", "python")
            with open(binpy, "w") as fh:
                fh.write(__SHIM__)
            os.chmod(binpy, 0o755)
            sys.exit(0)

        os.execv(REAL, [REAL] + args)
    """
    py_src = py_src.replace("__NOEXEC__", str(noexec_root.resolve())).replace(
        "__VENV_LOG__", str(venv_calls)
    ).replace("__SHIM__", repr(_shim_bin_python("", "pip_ok")))
    _write_python_wrapper(fake_bin, py_src)

    env = _base_env(fake_bin, tarball, home)
    try:
        res = subprocess.run(
            ["bash", str(REPO_ROOT / "install.sh"), "--dir", str(data_dir), "--non-interactive"],
            capture_output=True,
            text=True,
            env=env,
            timeout=60,
        )
    finally:
        _cleanup_shared_fallbacks()

    out = res.stdout + "\n" + res.stderr
    _assert_english(out, "noexec-skip output")
    assert res.returncode == 0, f"Installer failed:\n{out}"
    assert "Mount is marked noexec - skipping immediately." in out

    attempts = venv_calls.read_text(encoding="utf-8").splitlines() if venv_calls.exists() else []
    assert attempts, "Expected a venv to be created somewhere executable"
    for t in attempts:
        assert not Path(t).is_relative_to(noexec_root.resolve()), f"venv created on noexec path: {t}"

    code_dir = home / ".local" / "share" / "numberfinder"
    assert (code_dir / "bot.py").is_file()
    assert (data_dir / "c.csv").is_file()


def test_installer_bootstraps_pip_without_ensurepip_or_system_pip(tmp_path: Path) -> None:
    """Simulate VPS where apt failed so `python3-venv` (ensurepip) and `python3-pip` are missing."""
    data_dir = tmp_path / "aws-bot"
    data_dir.mkdir()
    with zipfile.ZipFile(data_dir / "d.zip", "w") as zf:
        zf.writestr("d.csv", "phone\n09123334455\n")

    tarball = _write_offline_repo_tarball(tmp_path)
    fake_bin = tmp_path / "fakebin"
    _write_simple_stubs(fake_bin)

    py_src = """
        import os, subprocess, sys

        REAL = "__REAL__"
        BASE_PY = "__BASE__"
        args = sys.argv[1:]

        if "-c" in args:
            code = args[args.index("-c") + 1]
            if "import os, pip" in code:
                sys.exit(1)

        if len(args) >= 2 and args[0] == "-m" and args[1] == "venv":
            target = os.path.realpath(args[-1])
            if "--without-pip" not in args:
                sys.stderr.write("ensurepip is not available\\n")
                sys.exit(1)
            subprocess.run([BASE_PY, "-m", "venv", "--without-pip", target], check=True)
            binpy = os.path.join(target, "bin", "python")
            venv_dir = os.path.dirname(os.path.dirname(binpy))
            if os.path.lexists(binpy):
                os.remove(binpy)
            with open(binpy, "w") as fh:
                fh.write(__SHIM_PREFIX__ + repr(venv_dir) + __SHIM_SUFFIX__)
            os.chmod(binpy, 0o755)
            sys.exit(0)

        os.execv(REAL, [REAL] + args)
    """
    shim_tmpl = _shim_bin_python("__VDIR__", "getpip_needed")
    pre, post = shim_tmpl.split('"__VDIR__"')
    # Build shim inside wrapper with proper double-quoted venv path.
    wrapper_shim_expr = (
        repr(pre + '"') + " + venv_dir + " + repr('"\n' + post.split("\n", 1)[1])
    )
    py_src = py_src.replace("__SHIM_PREFIX__ + repr(venv_dir) + __SHIM_SUFFIX__", wrapper_shim_expr)
    _write_python_wrapper(fake_bin, py_src)

    fake_curl = fake_bin / "curl"
    fake_curl.write_text(
        textwrap.dedent(
            """\
            #!/bin/sh
            out=""
            prev=""
            for a in "$@"; do
              if [ "$prev" = "-o" ]; then out="$a"; fi
              prev="$a"
            done
            case "$*" in
              *get-pip.py*) printf 'print("FAKE_GET_PIP_FILE")\\n' > "$out"; exit 0 ;;
            esac
            exit 1
            """
        ),
        encoding="utf-8",
    )
    fake_curl.chmod(0o755)

    home = tmp_path / "home"
    home.mkdir()
    env = _base_env(fake_bin, tarball, home)
    try:
        res = subprocess.run(
            ["bash", str(REPO_ROOT / "install.sh"), "--dir", str(data_dir), "--non-interactive"],
            capture_output=True,
            text=True,
            env=env,
            timeout=60,
        )
    finally:
        _cleanup_shared_fallbacks()

    out = res.stdout + "\n" + res.stderr
    _assert_english(out, "get-pip bootstrap output")
    assert res.returncode == 0, f"Installer failed when ensurepip/system pip missing:\n{out}"
    assert "System pip is missing too" in out
    assert "GETPIP_BOOTSTRAP_EXECUTED" in out
    assert (data_dir / "d.csv").is_file()
    code_dir = data_dir / ".numberfinder"
    assert (code_dir / "bot.py").is_file()


def test_installer_real_noexec_mount_with_failing_apt_and_auto_start(tmp_path: Path) -> None:
    """Real noexec bind mount for DATA_DIR and HOME, failing apt, auto-start bot in English."""
    mount_root = Path(f"/tmp/nf_freeze_noexec_{os.getpid()}")
    src_dir = Path(f"/tmp/nf_freeze_src_{os.getpid()}")
    for p in (mount_root, src_dir):
        if p.exists():
            shutil.rmtree(p, ignore_errors=True)
        p.mkdir(parents=True)

    mnt = mount_root / "mnt"
    mnt.mkdir()
    mounted = False

    try:
        subprocess.run(["sudo", "-n", "mount", "--bind", str(src_dir), str(mnt)], check=True, timeout=15)
        subprocess.run(["sudo", "-n", "mount", "-o", "remount,bind,noexec", str(mnt)], check=True, timeout=15)
        mounted = True

        data_dir = mnt / "aws-bot"
        home = mnt / "home"
        data_dir.mkdir()
        home.mkdir()
        with zipfile.ZipFile(data_dir / "pack.zip", "w") as zf:
            zf.writestr("ok.csv", "phone\n09124445566\n")

        tarball = _write_offline_repo_tarball(
            tmp_path, bot_py_text='print("BOT_AUTOSTART_NOEXEC_OK", flush=True)\n'
        )
        fake_bin = tmp_path / "fakebin"
        _write_simple_stubs(fake_bin, sudo_ok_for_true=True)

        apt_log = tmp_path / "apt.log"
        fake_apt = fake_bin / "apt-get"
        fake_apt.write_text(
            f'#!/bin/sh\necho "apt $*" >> "{apt_log}"\nexit 1\n',
            encoding="utf-8",
        )
        fake_apt.chmod(0o755)

        py_src = """
            import os, subprocess, sys

            REAL = "__REAL__"
            args = sys.argv[1:]
            if len(args) >= 2 and args[0] == "-m" and args[1] == "venv":
                target = os.path.realpath(args[-1])
                import shutil
                shutil.rmtree(target, ignore_errors=True)
                subprocess.run(["__BASE__", "-m", "venv", "--without-pip", target], check=True)
                binpy = os.path.join(target, "bin", "python")
                if os.path.lexists(binpy):
                    os.remove(binpy)
                with open(binpy, "w") as fh:
                    fh.write(__SHIM__)
                os.chmod(binpy, 0o755)
                sys.exit(0)
            os.execv(REAL, [REAL] + args)
        """.replace("__SHIM__", repr(_shim_bin_python("", "pip_ok")))
        _write_python_wrapper(fake_bin, py_src)

        env = _base_env(fake_bin, tarball, home)
        env["START_BOT"] = "1"
        env["BOT_TOKEN"] = "123456789:dummy_test_token_not_a_secret"

        res = subprocess.run(
            ["bash", str(REPO_ROOT / "install.sh"), "--dir", str(data_dir), "--non-interactive"],
            capture_output=True,
            text=True,
            env=env,
            timeout=120,
        )
        out = res.stdout + "\n" + res.stderr
        _assert_english(out, "real noexec mount installer output")
        assert res.returncode == 0, f"Installer failed on real noexec mount:\n{out}"
        assert "Mount is marked noexec - skipping immediately." in out
        assert "WARN: apt-get update did not succeed" in out
        assert "BOT_AUTOSTART_NOEXEC_OK" in out
        assert (data_dir / "ok.csv").is_file()

        fallback = Path(f"/var/tmp/numberfinder-{os.getuid()}")
        assert (fallback / "bot.py").is_file(), f"Expected app in executable fallback {fallback}:\n{out}"
        assert f"DB_DIR={data_dir.resolve()}" in (fallback / ".env").read_text(encoding="utf-8")
    finally:
        if mounted:
            subprocess.run(["sudo", "-n", "umount", str(mnt)], check=False, timeout=15)
        shutil.rmtree(mount_root, ignore_errors=True)
        shutil.rmtree(src_dir, ignore_errors=True)
        _cleanup_shared_fallbacks()
