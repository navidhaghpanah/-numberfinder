"""Extract compressed database archives inside the configured ``DB_DIR`` folder.

Typical VPS workflow: the user creates a folder named ``bot`` (for example
``/root/bot``) and puts their own database files and compressed archives
(``.zip``, ``.rar``, ``.7z``, ``.tar.gz`` ...) directly inside it.  Running
``install.sh`` (one line), ``extract_data.py``, ``bot.py`` or ``webapp.py`` extracts
all archives straight into that folder so the bot searches for data right there.

Safety properties:
- Archives are unpacked into a fresh hidden staging folder inside ``DB_DIR``
  (``DB_DIR/.extract_tmp/<uuid>``) on the same filesystem.  Half-extracted files are
  invisible to the indexer (which ignores hidden folders) and moving finished
  files into ``DB_DIR`` is an instant rename.
- Only regular files are moved into ``DB_DIR``: symlinks and hard links are never
  followed or created, and member names with ``..`` segments or NUL bytes are skipped.
- ``.env``, ``bot.db*``, ``localindex.db*``, ``.extract_state.json`` and internal app
  folders (like ``.numberfinder``) are never overwritten by archive contents.
- Archives that were already extracted (tracked by size + mtime in
  ``.extract_state.json``) are skipped on later runs unless ``force=True`` or the
  archive itself changed.
- Passwords come from ``ARCHIVE_PASSWORD`` / ``ARCHIVE_PASSWORDS`` in ``.env`` (or
  ``--password`` on the command line).  Missing/wrong passwords never crash the bot.
"""

from __future__ import annotations

import argparse
import bz2
import gzip
import logging
import lzma
import os
import re
import shutil
import stat
import tarfile
import tempfile
import uuid
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import py7zr
import pyzipper
import rarfile
import zstandard as zstd

import config
import dbsearch

logger = logging.getLogger("extract_data")

ProgressCallback = Callable[[str], None] | None

STATE_FILENAME = ".extract_state.json"
TMP_DIR_NAME = ".extract_tmp"
INTERNAL_PROTECTED_DIRS = {TMP_DIR_NAME, ".numberfinder", ".git", ".venv", "venv"}
INTERNAL_PROTECTED_FILES = {".env", STATE_FILENAME}
CHUNK_SIZE = 256 * 1024

# Multi-volume parts that must NOT be processed as standalone archives: the first
# volume (.part1.rar / .part01.rar) already pulls the rest of the chain.
_RE_RAR_PART = re.compile(r"\.part(\d+)\.rar$", re.IGNORECASE)
_RE_RAR_R_VOL = re.compile(r"\.r\d{2,}$", re.IGNORECASE)
_RE_7Z_NUM_VOL = re.compile(r"\.7z\.(\d+)$", re.IGNORECASE)
_RE_TAR_ZST = (".tar.zst", ".tzst")

# Helpful set for documentation and web panel labels.
ARCHIVE_SUFFIXES = (
    ".zip",
    ".rar",
    ".part1.rar",
    ".7z",
    ".tar",
    ".tar.gz",
    ".tgz",
    ".tar.bz2",
    ".tbz2",
    ".tar.xz",
    ".txz",
    ".tar.zst",
    ".tzst",
    ".gz",
    ".bz2",
    ".xz",
    ".zst",
)


def _is_nonfirst_volume(name_lower: str) -> bool:
    m = _RE_RAR_PART.search(name_lower)
    if m and int(m.group(1)) != 1:
        return True
    if _RE_RAR_R_VOL.search(name_lower):
        return True
    m7 = _RE_7Z_NUM_VOL.search(name_lower)
    if m7 and int(m7.group(1)) != 1:
        return True
    return False


def archive_kind(path_or_name: str | os.PathLike[str]) -> str | None:
    """Return backend kind ('zip', '7z', 'rar', 'tar', 'gz', 'bz2', 'xz', 'zst') or None.

    Multi-part continuation files such as ``.part2.rar`` or ``.r00`` return None
    because their first volume is extracted as a whole chain.
    """
    name = os.path.basename(str(path_or_name)).lower()
    if not name:
        return None
    if _is_nonfirst_volume(name):
        return None
    if name.endswith((".tar.gz", ".tgz")):
        return "tar"
    if name.endswith((".tar.bz2", ".tbz2")):
        return "tar"
    if name.endswith((".tar.xz", ".txz")):
        return "tar"
    if name.endswith(_RE_TAR_ZST):
        return "tar"
    if name.endswith(".tar"):
        return "tar"
    if name.endswith(".part1.rar") or name.endswith(".rar"):
        return "rar"
    if name.endswith(".7z.001"):
        return "7z_cli"
    if name.endswith(".7z"):
        return "7z"
    if name.endswith(".zip"):
        return "zip"
    if name.endswith(".gz"):
        return "gz"
    if name.endswith(".bz2"):
        return "bz2"
    if name.endswith(".xz"):
        return "xz"
    if name.endswith(".zst"):
        return "zst"
    return None


def is_archive_name(path_or_name: str | os.PathLike[str]) -> bool:
    return archive_kind(path_or_name) is not None


def is_supported_upload_name(filename: str) -> bool:
    """True for normal data formats indexed by dbsearch OR supported archives."""
    name = os.path.basename(filename.replace("\\", "/")).lower()
    if not name or name.startswith("."):
        return False
    ext = Path(name).suffix.lower()
    return ext in dbsearch.SUPPORTED_EXTENSIONS or is_archive_name(name)


def find_archives(base_dir: Path) -> list[Path]:
    """Find archives directly in ``base_dir`` and its visible subfolders.

    Hidden folders (``.venv``, ``.numberfinder``, ``.git``, ``.extract_tmp`` ...) and
    hidden dotfiles are skipped so tool/app files are never treated as datasets.
    """
    base_dir = base_dir.resolve()
    found: list[Path] = []
    if not base_dir.exists():
        return found
    skip_dirs = {"__pycache__", "node_modules"}
    for root, dirs, files in os.walk(base_dir, followlinks=False):
        dirs[:] = sorted(
            d
            for d in dirs
            if not d.startswith(".") and d not in skip_dirs and not (Path(root) / d).is_symlink()
        )
        for fname in sorted(files):
            if fname.startswith("."):
                continue
            fp = Path(root) / fname
            if fp.is_symlink():
                continue
            if archive_kind(fname) is not None:
                found.append(fp)
    return sorted(found)


def _safe_rel_path(raw_name: str) -> Path | None:
    """Convert an archive member name into a clean relative path, or None to skip.

    Handles Windows-style backslashes in zips, strips leading slashes/drive letters,
    rejects NUL bytes and any ``..`` traversal segment.
    """
    if not raw_name or "\x00" in raw_name:
        return None
    norm = str(raw_name).replace("\\", "/")
    norm = re.sub(r"^[A-Za-z]:", "", norm)
    parts: list[str] = []
    for seg in norm.split("/"):
        if seg in ("", "."):
            continue
        if seg == "..":
            return None
        if len(seg) > 200:
            seg = seg[:200]
        parts.append(seg)
    if not parts:
        return None
    return Path(*parts)


def _clean_member_name(raw_name: str) -> str | None:
    rel = _safe_rel_path(raw_name)
    return rel.as_posix() if rel is not None else None


def _protected_exact_paths(data_dir: Path) -> set[Path]:
    cfg = config.get_config()
    protected = {data_dir / STATE_FILENAME}
    for p in (cfg.db_index_path(), cfg.bot_db_path()):
        rp = p.resolve()
        protected.add(rp)
        for suf in ("-wal", "-shm", "-journal"):
            protected.add(Path(f"{rp}{suf}"))
    resolved_env = (data_dir / ".env").resolve()
    protected.add(resolved_env)
    return {p.resolve() if p.exists() else p for p in protected} | protected


def _move_extracted_into_bot(tmp_dir: Path, data_dir: Path) -> int:
    """Move real files from staging ``tmp_dir`` into ``data_dir`` (``bot`` folder).

    Never follows or moves symlinks, never writes through an existing symlinked
    directory, and never overwrites protected configuration/database files.
    """
    moved = 0
    protected = _protected_exact_paths(data_dir)

    def _ensure_dir(rel_dir: Path) -> Path | None:
        cur = data_dir
        for seg in rel_dir.parts:
            if seg in ("", "."):
                continue
            if len(rel_dir.parts) and seg in INTERNAL_PROTECTED_DIRS and cur == data_dir:
                return None
            nxt = cur / seg
            if nxt.is_symlink():
                return None
            if nxt.exists() and not nxt.is_dir():
                return None
            if not nxt.exists():
                try:
                    nxt.mkdir()
                except OSError:
                    return None
            cur = nxt
        return cur

    for root, dirs, files in os.walk(tmp_dir, followlinks=False):
        root_path = Path(root)
        # Prune symlink directories so os.walk never enters them.
        dirs[:] = sorted(d for d in dirs if not (root_path / d).is_symlink())
        for fname in sorted(files):
            src = root_path / fname
            if src.is_symlink() or not src.is_file():
                continue
            rel = src.relative_to(tmp_dir)
            if not rel.parts:
                continue
            top = rel.parts[0]
            # Never touch internal runtime folders (also hidden from the indexer).
            if top in INTERNAL_PROTECTED_DIRS or fname in INTERNAL_PROTECTED_FILES:
                continue
            target_parent = _ensure_dir(Path(*rel.parts[:-1]))
            if target_parent is None:
                continue
            dst = target_parent / fname
            dst_resolved = dst.resolve() if dst.exists() else dst
            if dst.is_symlink() or dst.is_dir():
                continue
            if dst_resolved in protected or dst in protected:
                continue
            try:
                shutil.move(str(src), str(dst))
                moved += 1
            except OSError as exc:
                logger.warning("Could not move extracted file %s: %s", fname, exc)
    return moved


def _progress(cb: ProgressCallback, msg: str) -> None:
    if cb is not None:
        try:
            cb(msg)
        except Exception:
            pass


def _password_candidates(passwords: list[str] | None) -> list[str | None]:
    base: list[str] = []
    if passwords is not None:
        base = [p for p in passwords if p]
    else:
        base = list(config.get_config().archive_passwords or [])
    out: list[str | None] = []
    for p in base:
        if p and p not in out:
            out.append(p)
    out.append(None)  # Always allow unencrypted archives too.
    return out


def _mk_member_file(tmp_dir: Path, rel: Path) -> Path:
    dst = tmp_dir
    for part in rel.parts:
        dst = dst / part
    dst.parent.mkdir(parents=True, exist_ok=True)
    return dst


# ---------------------------------------------------------------------------
# Per-format extractors: everything lands inside fresh ``tmp_dir`` only.
# ---------------------------------------------------------------------------


def _extract_zip(archive: Path, tmp_dir: Path, passwords: list[str | None]) -> str:
    """Extract .zip (plain, ZipCrypto or AES via pyzipper) into tmp_dir.

    Returns 'ok' or 'password_failed'.  Raises OSError/BadZipFile on real corruption.
    """
    pwds = passwords or [None]
    last_pw_err: Exception | None = None
    for pw in pwds:
        # Clean staging subfolder per attempt so partial files are never mixed.
        stage = tmp_dir / f"try_{uuid.uuid4().hex[:8]}"
        stage.mkdir(parents=True, exist_ok=True)
        had_enc = False
        try:
            with pyzipper.AESZipFile(str(archive), mode="r") as zf:
                for info in zf.infolist():
                    if info.is_dir():
                        continue
                    mode = (info.external_attr >> 16) & 0xFFFF
                    if mode and stat.S_ISLNK(mode):
                        continue  # Never restore symlinks from zip files.
                    rel = _safe_rel_path(info.filename)
                    if rel is None:
                        continue
                    is_enc = bool(info.flag_bits & 0x1)
                    had_enc = had_enc or is_enc
                    use_pwd: bytes | None = None
                    if is_enc:
                        if not pw:
                            continue  # Encrypted entry, try next password candidate.
                        use_pwd = pw.encode("utf-8")
                    dst = _mk_member_file(stage, rel)
                    with zf.open(info, mode="r", pwd=use_pwd) as src_f, open(dst, "wb") as out_f:
                        shutil.copyfileobj(src_f, out_f, length=CHUNK_SIZE)
            # If archive is encrypted and NONE of the candidates opened any entry
            # (and there were no unencrypted files), signal password failure.
            if had_enc:
                has_any_file = any(p.is_file() for p in stage.rglob("*"))
                if not has_any_file:
                    last_pw_err = RuntimeError("encrypted")
                    shutil.rmtree(stage, ignore_errors=True)
                    continue
            # Move extracted files one level up into tmp_dir root (staging dir itself
            # is cleaned by caller; keep all content inside tmp_dir for mover).
            _move_within_staging(stage, tmp_dir)
            shutil.rmtree(stage, ignore_errors=True)
            return "ok"
        except RuntimeError as exc:
            # Wrong password / bad password (ZipCrypto & WZ_AES raise RuntimeError).
            msg = str(exc).lower()
            shutil.rmtree(stage, ignore_errors=True)
            if "password" in msg or "encrypted" in msg or had_enc:
                last_pw_err = exc
                continue
            raise
        except (pyzipper.BadZipFile, zipfile.BadZipFile) as exc:
            shutil.rmtree(stage, ignore_errors=True)
            if had_enc:
                last_pw_err = exc
                continue
            raise
        except NotImplementedError:
            shutil.rmtree(stage, ignore_errors=True)
            # Unsupported compression method -> external 7z fallback if available.
            if _which_7z():
                return _extract_with_7z_cli(archive, tmp_dir, passwords)
            return "error"
        except (OSError, EOFError, zlib_error_types()) as exc:
            shutil.rmtree(stage, ignore_errors=True)
            if had_enc and pw is not None:
                last_pw_err = exc
                continue
            raise
    # All password candidates failed.  Report whether user provided a password or not.
    explicit_pw_tried = any(p is not None for p in (passwords or []))
    if last_pw_err is None:
        last_pw_err = RuntimeError("no password succeeded")
    return "wrong_password" if explicit_pw_tried else "password_required"


def _move_within_staging(stage: Path, tmp_root: Path) -> None:
    for item in sorted(stage.iterdir(), key=lambda p: p.name):
        dest = tmp_root / item.name
        shutil.move(str(item), str(dest))


def zlib_error_types() -> type[Exception]:
    import zlib

    return zlib.error


def _extract_7z(archive: Path, tmp_dir: Path, passwords: list[str | None]) -> str:
    """Extract normal .7z using pure-Python py7zr with password candidates."""
    saw_password_error = False
    for pw in (passwords or [None]):
        stage = tmp_dir / f"try_{uuid.uuid4().hex[:8]}"
        stage.mkdir(parents=True, exist_ok=True)
        try:
            with py7zr.SevenZipFile(str(archive), mode="r", password=pw) as z:
                names = z.getnames()
                safe_names: list[str] = []
                for n in names:
                    # Directory entries end with '/' or have no file extension -
                    # passing clean file names in targets extracts them cleanly.
                    clean = _clean_member_name(n)
                    if clean is not None and not n.endswith(("/", "\\")):
                        safe_names.append(n)
                if safe_names:
                    z.extract(path=str(stage), targets=safe_names, recursive=True)
            _move_within_staging(stage, tmp_dir)
            shutil.rmtree(stage, ignore_errors=True)
            return "ok"
        except py7zr.exceptions.PasswordRequired:
            saw_password_error = True
            shutil.rmtree(stage, ignore_errors=True)
            continue
        except (py7zr.exceptions.CrcError, lzma.LZMAError) as exc:
            # On encrypted 7z archives a wrong password typically surfaces as CrcError
            # or LZMAError; on an unencrypted one it is corruption (handled below).
            shutil.rmtree(stage, ignore_errors=True)
            if pw is not None:
                saw_password_error = True
                continue
            raise RuntimeError(f"7z archive error: {exc}") from exc
        except (py7zr.exceptions.Bad7zFile, py7zr.exceptions.DecompressionError, py7zr.exceptions.DecompressionBombError) as exc:
            shutil.rmtree(stage, ignore_errors=True)
            if pw is not None and ("password" in str(exc).lower() or "crc" in str(exc).lower()):
                saw_password_error = True
                continue
            raise RuntimeError(f"7z archive error: {exc}") from exc
        except OSError as exc:
            shutil.rmtree(stage, ignore_errors=True)
            if pw is not None and ("password" in str(exc).lower() or "key" in str(exc).lower()):
                saw_password_error = True
                continue
            raise
    return "password_required" if saw_password_error else "wrong_password"


def _ensure_local_tool_paths() -> None:
    """Make rootless tools unpacked into local tools dirs visible to shutil.which/rarfile."""
    here = Path(__file__).resolve().parent
    roots: list[Path] = []
    env_tools = os.environ.get("NF_TOOLS_DIR", "").strip()
    if env_tools:
        roots.append(Path(env_tools).expanduser())
    roots.append(here / "tools")

    extras: list[Path] = []
    for base in roots:
        for sub in (base / "usr" / "local" / "bin", base / "usr" / "bin", base / "bin", base):
            if sub not in extras:
                extras.append(sub)

    parts = [p for p in os.environ.get("PATH", "").split(os.pathsep) if p]
    for d in reversed(extras):
        s = str(d)
        if d.is_dir() and s not in parts:
            parts.insert(0, s)
    os.environ["PATH"] = os.pathsep.join(parts)

    # rarfile caches its chosen backend in CURRENT_SETUP; refresh it so newly added
    # local `unrar`/`unar` binaries are picked up immediately in the same process.
    try:
        rarfile.tool_setup(force=True)
    except Exception:
        pass


def _which_7z() -> str | None:
    _ensure_local_tool_paths()
    for cand in ("7z", "7zz", "7za"):
        p = shutil.which(cand)
        if p:
            return p
    return None


def _extract_with_7z_cli(archive: Path, tmp_dir: Path, passwords: list[str | None]) -> str:
    """Fallback extractor using 7z/7zz/7za binary into tmp_dir (non-interactive)."""
    exe = _which_7z()
    if not exe:
        return "tool_missing"
    import subprocess

    last_rc = 2
    for pw in (passwords or [None]):
        stage = tmp_dir / f"try_{uuid.uuid4().hex[:8]}"
        stage.mkdir(parents=True, exist_ok=True)
        flag = f"-p{pw}" if pw else "-p"  # bare -p disables interactive prompt in 7z
        cmd = [exe, "x", "-y", flag, "-bd", "-bso0", "-bsp0", f"-o{stage}", str(archive)]
        try:
            r = subprocess.run(cmd, cwd=str(stage), stdin=subprocess.DEVNULL, capture_output=True, timeout=1800)
            last_rc = r.returncode
        except (subprocess.SubprocessError, OSError) as exc:
            shutil.rmtree(stage, ignore_errors=True)
            logger.warning("7z command failed for %s: %s", archive.name, exc)
            return "error"
        if last_rc == 0:
            _move_within_staging(stage, tmp_dir)
            shutil.rmtree(stage, ignore_errors=True)
            return "ok"
        shutil.rmtree(stage, ignore_errors=True)
    # Return 7z exit code 2 = fatal/password; classify for reporting.
    return "password_required"


def _extract_rar(
    archive: Path,
    tmp_dir: Path,
    passwords: list[str | None],
    _allow_setup_fallback: bool = True,
) -> str:
    """Extract .rar via rarfile (unrar / 7z / bsdtar backend) with safe writes.

    Streams file contents ourselves through ``rf.open`` so symlinks or symlinked
    directory entries can never escape ``tmp_dir``.
    """
    _ensure_local_tool_paths()
    saw_pw_error = False
    saw_plain_pw_error = False
    for pw in (passwords or [None]):
        stage = tmp_dir / f"try_{uuid.uuid4().hex[:8]}"
        stage.mkdir(parents=True, exist_ok=True)
        try:
            rf = rarfile.RarFile(str(archive))
            if pw:
                rf.setpassword(pw)
            with rf:
                infos = rf.infolist()
                for info in infos:
                    if info.isdir() or info.is_symlink():
                        continue
                    rel = _safe_rel_path(info.filename)
                    if rel is None:
                        continue
                    dst = _mk_member_file(stage, rel)
                    try:
                        with rf.open(info) as src_f, open(dst, "wb") as out_f:
                            shutil.copyfileobj(src_f, out_f, length=CHUNK_SIZE)
                    except (rarfile.BadSymLinkError, IsADirectoryError):
                        # Symlink/hardlink guard - never write non-regular entries.
                        if dst.exists() and dst.is_file():
                            try:
                                dst.unlink()
                            except OSError:
                                pass
                        continue
            _move_within_staging(stage, tmp_dir)
            shutil.rmtree(stage, ignore_errors=True)
            return "ok"
        except (rarfile.PasswordRequired, rarfile.RarWrongPassword):
            saw_pw_error = True
            shutil.rmtree(stage, ignore_errors=True)
            continue
        except rarfile.NeedFirstVolume:
            shutil.rmtree(stage, ignore_errors=True)
            return "missing_volume"
        except (rarfile.BadRarFile, rarfile.RarCRCError) as exc:
            shutil.rmtree(stage, ignore_errors=True)
            # On password-protected archives a wrong key surfaces as BadRarFile.
            if pw is not None:
                saw_pw_error = True
                saw_plain_pw_error = True
                continue
            raise RuntimeError(f"rar archive corrupt: {exc}") from exc
        except rarfile.RarCannotExec as exc:
            shutil.rmtree(stage, ignore_errors=True)
            # If only a password-less backend (like bsdtar) is active, skip non-None
            # password candidates so unencrypted archives still get a chance.
            if pw is not None and "does not support passwords" in str(exc).lower():
                continue
            # Fallback to direct 7z CLI if rarfile found no configured backend.
            cli = _extract_with_7z_cli(archive, tmp_dir, passwords)
            if cli != "tool_missing":
                return cli
            # One more rarfile tool check in case 7za/7zz is named non-standard.
            if _allow_setup_fallback:
                try:
                    for seven in ("7zz", "7za"):
                        path = shutil.which(seven)
                        if path:
                            rarfile.SEVENZIP_TOOL = path
                            rarfile.tool_setup(
                                unrar=False, unar=False, bsdtar=False,
                                sevenzip=True, sevenzip2=True, force=True,
                            )
                            return _extract_rar(archive, tmp_dir, passwords, False)
                except Exception:
                    pass
            return "tool_missing"
        except FileNotFoundError as exc:
            shutil.rmtree(stage, ignore_errors=True)
            # Multi-volume chain missing a .partN.rar / .r00 file.
            if ".rar" in str(exc).lower() or ".r" in str(exc).lower():
                return "missing_volume"
            return "error"
        except rarfile.BadRarName:
            shutil.rmtree(stage, ignore_errors=True)
            return "missing_volume"
        except rarfile.NoRarEntry:
            # Some volume chains fail listing past first volume without all parts.
            shutil.rmtree(stage, ignore_errors=True)
            if ".part" in archive.name.lower():
                return "missing_volume"
            raise
    if saw_pw_error:
        # If at least one explicit password was tried, wrong password; else missing.
        explicit_tried = any(p is not None for p in (passwords or []))
        return "wrong_password" if (explicit_tried or saw_plain_pw_error) else "password_required"
    return "wrong_password"


def _extract_tar(archive: Path, tmp_dir: Path) -> str:
    """Extract .tar / .tar.gz / .tar.bz2 / .tar.xz / .tar.zst safely into tmp_dir."""
    name_lower = archive.name.lower()
    raw_f = None
    if name_lower.endswith((".tar.zst", ".tzst")):
        raw_f = open(archive, "rb")
        reader = zstd.ZstdDecompressor().stream_reader(raw_f)
        try:
            with tarfile.open(fileobj=reader, mode="r|*") as tf_obj:
                _tar_members_to_tmp(tf_obj, tmp_dir)
        finally:
            try:
                reader.close()
            except Exception:
                pass
            raw_f.close()
        return "ok"
    with tarfile.open(str(archive), mode="r:*") as tf_obj:
        _tar_members_to_tmp(tf_obj, tmp_dir)
    return "ok"


def _tar_members_to_tmp(tf: tarfile.TarFile, tmp_dir: Path) -> None:
    for m in tf:
        if m.issym() or m.islnk() or m.isdev():
            continue  # Never extract symlinks, hard links or device nodes.
        if not (m.isdir() or m.isfile()):
            continue
        rel = _safe_rel_path(m.name)
        if rel is None:
            continue
        target = tmp_dir.joinpath(*rel.parts)
        if m.isdir():
            target.mkdir(parents=True, exist_ok=True)
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        src = tf.extractfile(m)
        if src is None:
            continue
        try:
            with src, open(target, "wb") as out_f:
                shutil.copyfileobj(src, out_f, length=CHUNK_SIZE)
        except OSError as exc:
            logger.warning("Could not read member %s from tar archive: %s", m.name, exc)


def _extract_single_compressed(archive: Path, tmp_dir: Path, kind: str) -> str:
    """Handle single-file .gz / .bz2 / .xz / .zst (like contacts.csv.gz -> contacts.csv)."""
    name = archive.name
    lname = name.lower()
    if kind == "gz":
        out_name = name[:-3] if lname.endswith(".gz") else name + ".out"
    elif kind == "bz2":
        out_name = name[:-4] if lname.endswith(".bz2") else name + ".out"
    elif kind == "xz":
        out_name = name[:-3] if lname.endswith(".xz") else name + ".out"
    else:  # zst
        out_name = name[:-4] if lname.endswith(".zst") else name + ".out"
    safe_name = os.path.basename(out_name.replace("\\", "/")) or (name + ".extracted")
    dst = tmp_dir / safe_name
    with open(archive, "rb") as raw_f:
        if kind == "gz":
            stream = gzip.open(raw_f, "rb")
        elif kind == "bz2":
            stream = bz2.open(raw_f, "rb")
        elif kind == "xz":
            stream = lzma.open(raw_f, "rb")
        else:
            stream = zstd.ZstdDecompressor().stream_reader(raw_f)
        try:
            with stream, open(dst, "wb") as out_f:
                shutil.copyfileobj(stream, out_f, length=CHUNK_SIZE)
        finally:
            try:
                stream.close()
            except Exception:
                pass
    return "ok"


# ---------------------------------------------------------------------------
# Orchestration + state manifest
# ---------------------------------------------------------------------------


def _read_state(state_path: Path) -> dict[str, Any]:
    import json

    try:
        if state_path.is_file():
            data = json.loads(state_path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("archives"), dict):
                return data
    except Exception:
        pass
    return {"version": 1, "archives": {}}


def _write_state(state_path: Path, state: dict[str, Any]) -> None:
    import json

    tmp = state_path.with_name(f".{state_path.name}.{os.getpid()}.part")
    try:
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, state_path)
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


def _extract_one(
    archive: Path,
    data_dir: Path,
    passwords: list[str | None],
) -> tuple[str, int, str]:
    """Extract one archive; returns (status, files_written_to_bot, human_message)."""
    kind = archive_kind(archive.name)
    tmp_root = data_dir / TMP_DIR_NAME
    tmp_root.mkdir(parents=True, exist_ok=True)
    tmp_dir = Path(tempfile.mkdtemp(prefix=f"{uuid.uuid4().hex}_", dir=str(tmp_root)))
    try:
        if kind == "zip":
            code = _extract_zip(archive, tmp_dir, passwords)
        elif kind == "7z":
            code = _extract_7z(archive, tmp_dir, passwords)
        elif kind == "7z_cli":
            code = _extract_with_7z_cli(archive, tmp_dir, passwords)
        elif kind == "rar":
            code = _extract_rar(archive, tmp_dir, passwords)
        elif kind == "tar":
            code = _extract_tar(archive, tmp_dir)
        elif kind in {"gz", "bz2", "xz", "zst"}:
            code = _extract_single_compressed(archive, tmp_dir, kind)
        else:
            code = "unsupported"

        if code == "ok":
            count = _move_extracted_into_bot(tmp_dir, data_dir)
            return ("ok", count, f"Extracted {count} file(s) into data folder.")
        if code == "password_required":
            return (
                code,
                0,
                "Password required. Set ARCHIVE_PASSWORD (or ARCHIVE_PASSWORDS list) in .env.",
            )
        if code == "wrong_password":
            return (code, 0, "Wrong password. Put the correct password in .env (ARCHIVE_PASSWORD).")
        if code == "missing_volume":
            return (
                code,
                0,
                "Missing archive volume. Keep all parts (.part1.rar, .part2.rar / .r00...) in the same folder.",
            )
        if code == "tool_missing":
            return (
                code,
                0,
                "RAR extractor not found. Install unrar or 7z (e.g. 'sudo apt install unrar p7zip-full') or run install.sh.",
            )
        if code == "unsupported":
            return (code, 0, "Unsupported compression format.")
        return (code, 0, "Extraction did not complete.")
    except Exception as exc:
        logger.info("Extract failed for %s: %s: %s", archive.name, type(exc).__name__, exc)
        msg = str(exc) or type(exc).__name__
        if len(msg) > 140:
            msg = msg[:140]
        return ("error", 0, f"Archive open/extract error: {msg}")
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        # Remove empty .extract_tmp root quietly if nothing else is inside it.
        try:
            if tmp_root.exists() and not any(tmp_root.iterdir()):
                tmp_root.rmdir()
        except OSError:
            pass


def extract_all(
    base_dir: str | os.PathLike[str] | None = None,
    *,
    passwords: list[str | None] | None = None,
    force: bool = False,
    progress: ProgressCallback = None,
    state_path: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    """Extract new/changed archives in ``base_dir`` (default ``DB_DIR``) into ``base_dir``.

    Extracted data files land directly inside ``base_dir`` (keeping the archive's
    inner folder structure, which ``dbsearch`` scans recursively).  This function
    does NOT call ``dbsearch.rebuild`` itself so callers can decide when to index.
    """
    cfg = config.get_config()
    data_dir = (
        Path(base_dir).expanduser().resolve()
        if base_dir is not None
        else cfg.db_dir_path().resolve()
    )
    data_dir.mkdir(parents=True, exist_ok=True)
    _ensure_local_tool_paths()
    st_path = (
        Path(state_path).expanduser().resolve()
        if state_path is not None
        else data_dir / STATE_FILENAME
    )
    state = _read_state(st_path)
    state_arch: dict[str, Any] = state.setdefault("archives", {})
    archives = find_archives(data_dir)
    pw_list: list[str | None] = (
        list(passwords) if passwords is not None else list(cfg.archive_passwords or [])
    )
    candidates = _password_candidates(pw_list)

    results: list[dict[str, Any]] = []
    extracted_count = 0
    skipped_count = 0
    failed_count = 0
    total_files = 0

    for arch in archives:
        try:
            st = arch.stat()
            size, mtime_ns = st.st_size, st.st_mtime_ns
        except OSError:
            continue
        rel = arch.relative_to(data_dir).as_posix()
        prev = state_arch.get(rel)
        if (
            not force
            and isinstance(prev, dict)
            and prev.get("status") == "ok"
            and prev.get("size") == size
            and prev.get("mtime_ns") == mtime_ns
        ):
            skipped_count += 1
            results.append({"archive": rel, "status": "skipped", "files": 0, "message": "Already extracted."})
            continue

        try:
            size_mb = round(size / (1024 * 1024), 1)
        except Exception:
            size_mb = 0
        _progress(progress, f"Extracting archive: {rel} ({size_mb} MB)...")
        code, files_count, msg = _extract_one(arch, data_dir, candidates)
        if code == "ok":
            extracted_count += 1
            total_files += files_count
            state_arch[rel] = {
                "size": size,
                "mtime_ns": mtime_ns,
                "status": "ok",
                "extracted_files": files_count,
                "extracted_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            }
            _progress(progress, f"[OK] {rel}: {files_count} file(s) extracted.")
        else:
            failed_count += 1
            state_arch.pop(rel, None)
            _progress(progress, f"[WARN] {rel}: {msg}")
        results.append({"archive": rel, "status": code, "files": files_count, "message": msg})
        _write_state(st_path, state)

    return {
        "data_dir": str(data_dir),
        "archives_found": len(archives),
        "extracted": extracted_count,
        "skipped": skipped_count,
        "failed": failed_count,
        "files_extracted": total_files,
        "results": results,
    }


def format_summary(summary: dict[str, Any]) -> str:
    lines = [
        "Archive extraction summary",
        f"- Data folder (DB_DIR): {summary.get('data_dir', '')}",
        f"- Archives found:       {summary.get('archives_found', 0)}",
        f"- Extracted now:        {summary.get('extracted', 0)} ({summary.get('files_extracted', 0)} files)",
        f"- Already up to date:   {summary.get('skipped', 0)}",
    ]
    failed = summary.get("failed", 0)
    if failed:
        lines.append(f"- Errors / need password: {failed}")
    for item in (summary.get("results") or [])[:20]:
        if item.get("status") not in ("ok", "skipped"):
            lines.append(f"  * {item.get('archive')}: {item.get('message')}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Extract compressed archives (zip, rar, 7z, tar...) into DB_DIR and index data files."
    )
    parser.add_argument("--dir", default=None, help="Data/archive folder (default: DB_DIR from .env)")
    parser.add_argument(
        "--password",
        action="append",
        default=[],
        help="Archive password (repeat --password for multiple passwords)",
    )
    parser.add_argument("--force", action="store_true", help="Re-extract all archives, even previously extracted ones")
    parser.add_argument("--no-index", action="store_true", help="Only extract, do not rebuild the search index")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(levelname)s | %(message)s")
    cfg = config.get_config()
    data_dir = Path(args.dir).expanduser().resolve() if args.dir else cfg.db_dir_path().resolve()
    if args.dir:
        # Index exactly the folder passed via --dir (not a different DB_DIR from .env).
        cfg.db_dir = str(data_dir)
    passwords = [p for p in (args.password or []) if p] + list(cfg.archive_passwords or [])
    summary = extract_all(data_dir, passwords=passwords or None, force=bool(args.force), progress=print)
    print(format_summary(summary), flush=True)

    if not args.no_index:
        print("Updating local database index...", flush=True)
        res = dbsearch.rebuild(full=bool(args.force))
        total_rows = int(res.get("total_rows", 0) or 0)
        print(
            f"Index ready: {total_rows} rows "
            f"({res.get('files_indexed', 0)} files indexed, {res.get('files_skipped', 0)} unchanged).",
            flush=True,
        )
        if total_rows == 0:
            idx_dir = cfg.db_dir_path().resolve()
            print("=" * 68, flush=True)
            print("NOTE: Your local search database is EMPTY (0 rows indexed)!", flush=True)
            print(f"The bot will search ONLY this folder (DB_DIR): {idx_dir}", flush=True)
            print("No supported data files were found here. To make search work:", flush=True)
            print("  1) Put your archives (.zip, .rar, .7z, .tar...) or extracted data files", flush=True)
            print("     (.csv, .tsv, .txt, .jsonl, .xlsx, .sqlite, .db) into that DB_DIR folder", flush=True)
            print("     (NOT inside hidden folders starting with a dot).", flush=True)
            print("  2) In Telegram (from an admin account) send /rebuild, or run extract_data.py again.", flush=True)
            print("  3) You can check DB_DIR and row count in Telegram with /dbstatus (admin only).", flush=True)
            print("If your archives are in a different folder, either move/copy them into DB_DIR", flush=True)
            print("or point the bot at them via --dir PATH here / DB_DIR=PATH in the app .env file.", flush=True)
            print("=" * 68, flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
